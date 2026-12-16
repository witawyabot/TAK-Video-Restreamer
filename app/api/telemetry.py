"""
Live drone position from a feed's KLV (MISB ST 0601) for the map views.

GET /api/telemetry/<stream>  ->  latest decoded position, sensor footprint and
                                 a short track history, as JSON.

Nothing runs until somebody asks: the first request for a feed starts one
FFmpeg reader that copies just the KLV data track out of MediaMTX's SRT output
(the only output that keeps KLV as a plain data track), and the reader stops
again once nobody has asked for that feed for a little while. Every viewer of
the same feed shares that one reader.
"""
from flask import Blueprint, jsonify
import logging
import os
import re
import subprocess
import threading
import time
from collections import deque
from urllib.parse import urlparse

from app.config import MEDIAMTX_RTSP_URL
from app.services.srt import key_param
from shared.klv import UnifiedKLVParser, UAS_LOCAL_SET_KEY, decode_ber_length

logger = logging.getLogger(__name__)

telemetry_bp = Blueprint('telemetry', __name__)

_NAME_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,64}$')
_IDLE_STOP_SECS = 20      # stop reading a feed nobody has looked at for this long
_NO_KLV_AFTER_SECS = 12   # say "no map data" if nothing decodes for this long
_TRACK_POINTS = 600

_SRT_HOST = urlparse(MEDIAMTX_RTSP_URL).hostname or '127.0.0.1'
_SRT_PORT = int(os.environ.get('MEDIAMTX_SRT_PORT', '8890'))


def _val(tags, name):
    item = tags.get(name)
    if not item or not item.get('decoded'):
        return None
    v = item.get('absolute_value', item.get('value'))
    return v if isinstance(v, (int, float)) else None


def _text(tags, name):
    item = tags.get(name)
    v = item.get('value') if item else None
    return v if isinstance(v, str) and v.strip() else None


def _summarise(tags):
    """Pick out what the map needs from a decoded ST 0601 packet."""
    s = {
        'sensor': None, 'frame_center': None, 'footprint': None, 'target': None,
        'heading': _val(tags, 'Platform Heading Angle'),
        'altitude_m': _val(tags, 'Sensor True Altitude') or _val(tags, 'Sensor Ellipsoid Height'),
        'slant_range_m': _val(tags, 'Slant Range'),
        'hfov': _val(tags, 'Sensor Horizontal Field of View'),
        'ground_speed_ms': _val(tags, 'Platform Ground Speed'),
        'name': (_text(tags, 'Platform Call Sign') or _text(tags, 'Platform Tail Number')
                 or _text(tags, 'Platform Designation') or _text(tags, 'Mission ID')),
        'sensor_name': _text(tags, 'Image Source Sensor'),
        'klv_time': _val(tags, 'Precision Time Stamp'),
    }
    lat, lon = _val(tags, 'Sensor Latitude'), _val(tags, 'Sensor Longitude')
    if lat is not None and lon is not None:
        s['sensor'] = [lat, lon]
    lat, lon = _val(tags, 'Frame Center Latitude'), _val(tags, 'Frame Center Longitude')
    if lat is not None and lon is not None:
        s['frame_center'] = [lat, lon]
    lat, lon = _val(tags, 'Target Location Latitude'), _val(tags, 'Target Location Longitude')
    if lat is not None and lon is not None:
        s['target'] = [lat, lon]
    corners = []
    for i in range(1, 5):
        la = _val(tags, f'Corner Latitude Point {i} (Full)')
        lo = _val(tags, f'Corner Longitude Point {i} (Full)')
        if la is None or lo is None:   # fall back to offset corners (made absolute by the parser)
            la = _val(tags, f'Offset Corner Latitude Point {i}')
            lo = _val(tags, f'Offset Corner Longitude Point {i}')
        if la is None or lo is None:
            corners = None
            break
        corners.append([la, lo])
    s['footprint'] = corners
    return s


class _FeedReader:
    def __init__(self, stream):
        self.stream = stream
        self.lock = threading.Lock()
        self.last_access = time.time()
        self.started = time.time()
        self.latest = None
        self.latest_at = None
        self.packets = 0
        self.track = deque(maxlen=_TRACK_POINTS)
        self.state = 'starting'      # starting | live | no_klv | offline
        self.proc = None
        self.parser = UnifiedKLVParser(stream_name=stream)
        self.thread = threading.Thread(target=self._run, name=f'klv-{stream}', daemon=True)
        self.thread.start()

    # -- reading -----------------------------------------------------------
    def _run(self):
        while time.time() - self.last_access < _IDLE_STOP_SECS:
            self._read_once()
            if time.time() - self.last_access < _IDLE_STOP_SECS:
                time.sleep(2)  # feed dropped or not up yet: try again shortly
        with _readers_lock:
            if _readers.get(self.stream) is self:
                del _readers[self.stream]
        logger.info('Telemetry reader for %s stopped (no viewers)', self.stream)

    def _read_once(self):
        url = (f'srt://{_SRT_HOST}:{_SRT_PORT}?streamid=read:{self.stream}'
               f'&latency=120000&connect_timeout=5000000{key_param()}')
        cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
               '-analyzeduration', '2000000', '-probesize', '2000000',
               '-i', url, '-map', '0:d:0', '-c', 'copy', '-f', 'data', 'pipe:1']
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except FileNotFoundError:
            self.state = 'offline'
            logger.error('ffmpeg not found; live map data unavailable')
            time.sleep(10)
            return
        stderr_lines = []
        threading.Thread(target=lambda: stderr_lines.extend(
            self.proc.stderr.read().decode('utf-8', 'replace').splitlines()[-5:]), daemon=True).start()
        watchdog = threading.Thread(target=self._watchdog, args=(self.proc,), daemon=True)
        watchdog.start()

        buf = b''
        try:
            while True:
                chunk = self.proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                buf = self._consume(buf)
        finally:
            try:
                self.proc.kill()
            except Exception:
                pass
            self.proc.wait()
        err = ' '.join(stderr_lines)
        if 'matches no streams' in err:
            self.state = 'no_klv'     # the feed has no KLV track at all
        elif self.state != 'no_klv':
            self.state = 'offline'
        if err:
            logger.debug('Telemetry reader %s: %s', self.stream, err)

    def _watchdog(self, proc):
        """Stop the reader when nobody is looking, and flag feeds whose KLV track stays empty."""
        while proc.poll() is None:
            idle = time.time() - self.last_access
            if idle > _IDLE_STOP_SECS:
                proc.kill()
                return
            quiet_since = self.latest_at or self.started
            if time.time() - quiet_since > _NO_KLV_AFTER_SECS:
                self.state = 'no_klv'
            time.sleep(1)

    def _consume(self, buf):
        key = UAS_LOCAL_SET_KEY
        while True:
            start = buf.find(key)
            if start < 0:
                return buf[-(len(key) - 1):]          # keep a possible partial key
            length, offset = decode_ber_length(buf, start + 16)
            if length is None:
                if len(buf) - start > 32:
                    buf = buf[start + 1:]             # garbage that looked like a key
                    continue
                return buf[start:]
            end = offset + length
            if end > len(buf):
                return buf[start:]                    # wait for the rest of the packet
            self._handle(buf[start:end])
            buf = buf[end:]

    def _handle(self, packet):
        parsed = self.parser.parse_klv_packet(packet)
        if parsed.get('error'):
            return
        summary = _summarise(parsed.get('tags', {}))
        if not (summary['sensor'] or summary['frame_center']):
            return
        now = time.time()
        with self.lock:
            self.latest = summary
            self.latest_at = now
            self.packets += 1
            self.state = 'live'
            point = summary['sensor'] or summary['frame_center']
            if not self.track or (abs(self.track[-1][0] - point[0]) + abs(self.track[-1][1] - point[1])) > 1e-6:
                self.track.append([round(point[0], 7), round(point[1], 7)])

    # -- answering ---------------------------------------------------------
    def snapshot(self):
        self.last_access = time.time()
        with self.lock:
            age = (time.time() - self.latest_at) if self.latest_at else None
            state = self.state
            if state == 'live' and age is not None and age > 5:
                state = 'stale'
            return {
                'stream': self.stream,
                'state': state,
                'age_s': round(age, 1) if age is not None else None,
                'packets': self.packets,
                'telemetry': self.latest,
                'track': list(self.track),
            }


_readers = {}
_readers_lock = threading.Lock()


@telemetry_bp.route('/api/telemetry/<stream>', methods=['GET'])
def get_telemetry(stream):
    if not _NAME_RE.match(stream):
        return jsonify({'error': 'Invalid feed name'}), 400
    with _readers_lock:
        reader = _readers.get(stream)
        if reader is None or not reader.thread.is_alive():
            reader = _FeedReader(stream)
            _readers[stream] = reader
            logger.info('Telemetry reader for %s started', stream)
    return jsonify(reader.snapshot())
