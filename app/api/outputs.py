"""
Push outputs: send a feed out to another server, instead of that server
having to pull it from here.

Each output is "feed -> destination address". The destination's scheme picks
how it is sent:

  udp://host:port               MPEG-TS over plain UDP (unicast or multicast).
                                Keeps KLV. Most upstream media servers and
                                TAK tools can listen for this.
  srt://host:port[?streamid=..] MPEG-TS over SRT (caller). Keeps KLV.
  rtsp://host:port/path         RTSP publish (ANNOUNCE/RECORD). By default the
                                whole MPEG-TS (video + KLV) is sent as one
                                MP2T track (RTP payload 33), the way UAS tools
                                do it; receivers such as MediaMTX
                                (rtspDemuxMpegts) unpack it into H.264 + KLV.
                                packaging="plain" sends separate video/audio
                                tracks instead (no KLV; FFmpeg has no RTP
                                payloader for a KLV track).
  rtmp://host[:port]/app/key    RTMP publish. Video/audio only.

Every output is one FFmpeg process copying (not re-encoding) from MediaMTX's
SRT output, which carries KLV as a plain data track. If the feed or the far
end goes away, the output keeps retrying until it is turned off.

Outputs are saved to DATA_DIR/outputs.json and restart with the app.

  GET    /api/outputs              list with live status
  POST   /api/outputs              {stream, url, enabled?, name?}
  PUT    /api/outputs/<id>         any of {stream, url, enabled, name}
  DELETE /api/outputs/<id>

  GET  /api/upstream               automatic push of every feed to one parent
  PUT  /api/upstream               server: {server, group, enabled, cot_enabled, cot_port}
  POST /api/upstream/dismiss       "Not now" on the start-up prompt
  GET  /api/cot                    CoT relay (port 8087 -> upstream) status, see
                                   app/services/cot_relay.py
  GET  /api/cot/messages[?after=ID] recent CoT, newest first (no XML)
  GET  /api/cot/messages/<id>      one message with its XML
  GET/PUT /api/cot/settings        {enabled, server, port, tls, check_name, limit, allow}
  POST/DELETE /api/cot/cert/<ca|client>  certificates for TLS (multipart: file,
                                   password, key), see app/services/cot_tls.py
"""
from flask import Blueprint, jsonify, request
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlparse

import requests

from app.config import DATA_DIR, MEDIAMTX_RTSP_URL, MEDIAMTX_API_URL
from app.auth import audit_log, write_private
from app.utils.names import redact
from app.services.srt import key_param
from app.services.ts_klv_fix import KlvAsyncFixer

logger = logging.getLogger(__name__)

outputs_bp = Blueprint('outputs', __name__)

_FILE = os.path.join(DATA_DIR, 'outputs.json')
_NAME_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,64}$')
_SCHEMES = ('udp', 'srt', 'rtsp', 'rtmp', 'rtmps')
_SRT_HOST = urlparse(MEDIAMTX_RTSP_URL).hostname or '127.0.0.1'
_SRT_PORT = int(os.environ.get('MEDIAMTX_SRT_PORT', '8890'))
_KEEPS_KLV = ('udp', 'srt')


def _validate_url(url):
    """Return (cleaned_url, error)."""
    url = (url or '').strip()
    if not url:
        return None, 'Enter the address to send to.'
    if len(url) > 500 or any(c in url for c in ' \t\r\n"\'`<>'):
        return None, 'That address contains characters that are not allowed.'
    p = urlparse(url)
    scheme = p.scheme.lower()
    if scheme not in _SCHEMES:
        return None, 'The address must start with udp://, srt://, rtsp:// or rtmp://'
    if not p.hostname:
        return None, 'The address needs a host, e.g. udp://100.96.1.20:5000'
    try:
        port = p.port
    except ValueError:
        return None, 'The port number is not valid.'
    if scheme in ('udp', 'srt') and not port:
        return None, f'{scheme.upper()} addresses need a port, e.g. {scheme}://100.96.1.20:5000'
    if scheme in ('rtsp', 'rtmp', 'rtmps') and not p.path.strip('/'):
        return None, f'{scheme.upper()} addresses need a stream path, e.g. {scheme}://server/live/drone1'
    return url, None


def _keeps_klv(cfg):
    scheme = urlparse(cfg['url']).scheme.lower()
    return scheme in _KEEPS_KLV or (scheme == 'rtsp' and cfg.get('packaging', 'ts') != 'plain')


def _src_url(stream):
    return (f'srt://{_SRT_HOST}:{_SRT_PORT}?streamid=read:{stream}'
            f'&latency=120000&connect_timeout=5000000{key_param()}')


_FAST = ['-probesize', '32', '-analyzeduration', '0']


def _uses_ts_pipe(url, packaging='ts'):
    """MPEG-TS outputs go through the KLV re-labeller (reader | fix | writer)."""
    scheme = urlparse(url).scheme.lower()
    return scheme in _KEEPS_KLV or (scheme == 'rtsp' and packaging != 'plain')


def _build_ts_pipeline(stream, url):
    """Reader: raw TS of the feed from MediaMTX. Writer: the same bytes, out to the destination."""
    base = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin']
    reader = base + _FAST + ['-f', 'mpegtsraw', '-i', _src_url(stream),
                             '-map', '0', '-c', 'copy', '-f', 'data', 'pipe:1']
    scheme = urlparse(url).scheme.lower()
    w_in = base + _FAST + ['-f', 'mpegtsraw', '-i', 'pipe:0', '-map', '0', '-c', 'copy']
    if scheme == 'rtsp':
        writer = w_in + ['-f', 'rtsp', '-rtsp_transport', 'tcp', url]
    else:
        out = url if 'pkt_size=' in url else url + ('&' if '?' in url else '?') + 'pkt_size=1316'
        writer = w_in + ['-f', 'data', out]
    return reader, writer


def _build_cmd(stream, url, packaging='ts'):
    """Single-process command for outputs that cannot carry KLV (RTSP plain, RTMP)."""
    scheme = urlparse(url).scheme.lower()
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-fflags', '+genpts', '-i', _src_url(stream)]
    if scheme == 'rtsp':
        cmd += ['-map', '0:v', '-map', '0:a?', '-c', 'copy', '-f', 'rtsp', '-rtsp_transport', 'tcp', url]
    else:  # rtmp / rtmps
        cmd += ['-map', '0:v', '-map', '0:a?', '-c', 'copy', '-f', 'flv', url]
    return cmd


def _feed_ready(stream):
    try:
        r = requests.get(f'{MEDIAMTX_API_URL}/v3/paths/get/{stream}', timeout=2)
        return r.status_code == 200 and bool(r.json().get('ready'))
    except Exception:
        return True   # can't tell: just try

class _Output:
    def __init__(self, cfg):
        self.id = cfg['id']
        self.cfg = cfg
        self.lock = threading.Lock()
        self.proc = None
        self.procs = []
        self.thread = None
        self.stop_evt = threading.Event()
        self.state = 'off'          # off | starting | sending | retrying
        self.since = None
        self.last_error = None
        self.restarts = 0

    # -- control -----------------------------------------------------------
    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_evt.clear()
        self.state = 'starting'
        self.thread = threading.Thread(target=self._run, name=f'output-{self.id}', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_evt.set()
        for p in list(getattr(self, 'procs', None) or ([self.proc] if self.proc else [])):
            if p and p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
        if self.thread:
            self.thread.join(timeout=5)
        self.state = 'off'
        self.since = None

    # -- worker ------------------------------------------------------------
    def _run(self):
        delay = 2
        while not self.stop_evt.is_set():
            stream, url = self.cfg['stream'], self.cfg['url']
            # Don't burn retries (and back off) while the feed itself is down:
            # check once a second and start the moment it is live.
            if not _feed_ready(stream):
                self.state, self.since = 'retrying', None
                self.last_error = f'Waiting for the feed "{stream}" to come online.'
                self.stop_evt.wait(1)
                continue
            errs = deque(maxlen=6)
            started = time.time()
            procs = []
            try:
                if _uses_ts_pipe(url, self.cfg.get('packaging', 'ts')):
                    procs = self._start_ts_pipeline(stream, url, errs)
                else:
                    procs = [subprocess.Popen(
                        _build_cmd(stream, url, self.cfg.get('packaging', 'ts')),
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                        creationflags=_NO_WINDOW)]
                    threading.Thread(target=_collect, args=(procs[0].stderr, errs), daemon=True).start()
            except FileNotFoundError:
                self.state, self.last_error = 'retrying', 'FFmpeg was not found.'
                self.stop_evt.wait(15)
                continue
            self.procs = procs
            self.proc = procs[-1]
            # Count it as "sending" once FFmpeg has stayed up a few seconds
            threading.Thread(target=self._mark_sending, args=(self.proc,), daemon=True).start()
            # When any stage exits, stop the rest
            while not self.stop_evt.is_set() and all(p.poll() is None for p in procs):
                time.sleep(0.25)
            for p in procs:
                if p.poll() is None:
                    try:
                        p.kill()
                    except Exception:
                        pass
            for p in procs:
                try:
                    p.wait(timeout=5)
                except Exception:
                    pass
            if self.stop_evt.is_set():
                break
            time.sleep(0.2)   # let stderr readers finish
            ran = time.time() - started
            self.last_error = _friendly_error(list(errs), self.cfg)
            self.state = 'retrying'
            self.since = None
            self.restarts += 1
            logger.info('Output %s (%s -> %s) stopped after %.0fs: %s', self.id, stream,
                        redact(url), ran, redact(' | '.join(errs)) or 'no message')
            delay = 2 if ran > 30 else min(delay * 2, 15)
            self.stop_evt.wait(delay)
        self.proc = None
        self.procs = []

    def _start_ts_pipeline(self, stream, url, errs):
        reader_cmd, writer_cmd = _build_ts_pipeline(stream, url)
        reader = subprocess.Popen(reader_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        try:
            writer = subprocess.Popen(writer_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
        except Exception:
            reader.kill()
            raise
        threading.Thread(target=_collect, args=(reader.stderr, errs), daemon=True).start()
        threading.Thread(target=_collect, args=(writer.stderr, errs), daemon=True).start()
        threading.Thread(target=_pump, args=(reader, writer), name=f'klvfix-{self.id}', daemon=True).start()
        return [reader, writer]
    def _mark_sending(self, proc):
        for _ in range(40):
            if proc.poll() is not None or self.stop_evt.is_set():
                return
            time.sleep(0.1)
        if proc.poll() is None and not self.stop_evt.is_set():
            self.state = 'sending'
            self.since = time.time()
            self.last_error = None

    def to_json(self):
        return {
            **self.cfg,
            'state': self.state if self.cfg.get('enabled') else 'off',
            'sending_for_s': round(time.time() - self.since) if self.since and self.state == 'sending' else None,
            'last_error': self.last_error if self.cfg.get('enabled') else None,
            'keeps_klv': _keeps_klv(self.cfg),
            'restarts': self.restarts,
        }


_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _collect(pipe, errs):
    try:
        for raw in pipe:
            line = raw.decode('utf-8', 'replace').strip()
            if line:
                errs.append(line)
    except Exception:
        pass


def _pump(reader, writer):
    """Copy the feed's TS from reader to writer, re-labelling KLV as async on the way."""
    fixer = KlvAsyncFixer()
    try:
        while True:
            chunk = reader.stdout.read1(65536) if hasattr(reader.stdout, 'read1') else reader.stdout.read(65536)
            if not chunk:
                break
            out = fixer.feed(chunk)
            if out:
                writer.stdin.write(out)
                writer.stdin.flush()
    except Exception:
        pass
    finally:
        for f in (writer.stdin, reader.stdout):
            try:
                f.close()
            except Exception:
                pass


def _friendly_error(lines, cfg):
    text = ' '.join(lines)
    low = text.lower()
    # FFmpeg names the URL that failed; our input is the local SRT read of the feed
    if 'streamid=read:' in low:
        return f'Waiting for the feed "{cfg["stream"]}" to come online.'
    if 'connection refused' in low or 'connection timed out' in low or 'timeout' in low:
        return 'Could not reach the destination. Check the address and that the other server is listening.'
    if 'unauthorized' in low or '401' in low or 'forbidden' in low or '403' in low:
        return 'The destination refused the stream (it may need a user name, password or stream key).'
    if 'no route to host' in low or 'network is unreachable' in low:
        return 'No network route to the destination. Is the VPN connected?'
    if 'invalid data' in low or 'could not find codec' in low or 'unsupported codec' in low:
        return 'The destination cannot accept this video format.'
    return (lines[-1][:200] if lines else 'Stopped unexpectedly; retrying.')


# --- persistence and registry ---------------------------------------------------
_outputs = {}
_reg_lock = threading.Lock()
_started = False


def _save():
    os.makedirs(DATA_DIR, exist_ok=True)
    data = [o.cfg for o in _outputs.values() if not o.cfg.get('auto')]
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix='.outputs-', suffix='.json')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, _FILE)


def _load():
    try:
        with open(_FILE, encoding='utf-8') as f:
            data = json.load(f)
        return [d for d in data if isinstance(d, dict) and d.get('id') and d.get('stream') and d.get('url')]
    except FileNotFoundError:
        return []
    except Exception:
        logger.exception('Could not read %s', _FILE)
        return []


def start_outputs():
    """Load saved outputs and start the enabled ones (called once at app start)."""
    global _started
    with _reg_lock:
        if _started:
            return
        _started = True
        for cfg in _load():
            o = _Output(cfg)
            _outputs[o.id] = o
            if cfg.get('enabled'):
                o.start()
    if _outputs:
        logger.info('Push outputs loaded: %d (%d on)', len(_outputs),
                    sum(1 for o in _outputs.values() if o.cfg.get('enabled')))
    threading.Thread(target=_auto_loop, name='upstream-auto-push', daemon=True).start()
    from app.services.cot_relay import start_relay
    start_relay(_cot_target)
    _apply_cot_limit()


# CoT settings live in DATA_DIR/cot.json: {enabled, server, port, tls, check_name} for
# forwarding, {limit, allow} for who may send CoT here.
# An empty "server" means the upstream (video) server. Until that file exists, the
# cot_* fields of upstream.json are used.
_COT_FILE = os.path.join(DATA_DIR, 'cot.json')
_cot = None


def _cot_cfg():
    global _cot
    if _cot is None:
        u = _upstream if _upstream is not None else _load_upstream()
        base = {'enabled': bool((u or {}).get('cot_enabled', True)), 'server': '',
                'port': int((u or {}).get('cot_port') or 8087), 'tls': False, 'check_name': False,
                'limit': False, 'allow': []}
        try:
            with open(_COT_FILE, encoding='utf-8') as f:
                d = json.load(f)
        except FileNotFoundError:
            return base                    # not saved yet: keep following upstream.json
        except Exception:
            logger.exception('Could not read %s', _COT_FILE)
            # never guess: it may have been set to TLS, or to accept a few senders only
            return dict(base, enabled=False, limit=True)
        _cot = {'enabled': bool(d.get('enabled', True)), 'server': str(d.get('server') or ''),
                'port': int(d.get('port') or 8087), 'tls': bool(d.get('tls')),
                'check_name': bool(d.get('check_name')), 'limit': bool(d.get('limit')),
                'allow': [str(a) for a in d.get('allow') or []]}
    return _cot


def _save_cot(cfg):
    global _cot
    os.makedirs(DATA_DIR, exist_ok=True)
    write_private(_COT_FILE, json.dumps(cfg, indent=2))
    _cot = dict(cfg)
    _apply_cot_limit()
    _nudge_cot()


def _apply_cot_limit():
    from app.services import cot_relay
    if not cot_relay.relay:
        return
    c = _cot_cfg()
    ranges = None
    if c['limit']:
        try:
            ranges = cot_relay.parse_allowed(c['allow'])
        except ValueError as e:
            logger.error('CoT: "%s" in cot.json is not an address; nobody can send CoT until it is fixed', e)
            ranges = []
    cot_relay.relay.set_allowed(ranges)


def _nudge_cot():
    from app.services import cot_relay
    if cot_relay.relay:
        cot_relay.relay.nudge()


def _cot_target():
    """Where received CoT goes: (host, port), (host, port, 'tls', cert revision, check name) or None."""
    c = _cot_cfg()
    if not c['enabled']:
        return None
    from app.services.cot_relay import split_host
    host = c['server']
    if not host:
        u = _upstream if _upstream is not None else _load_upstream()
        host = (u or {}).get('server', '')
    host = split_host(host)
    if not host:
        return None
    if c['tls']:
        from app.services import cot_tls
        return (host, c['port'], 'tls', cot_tls.revision(), c['check_name'])
    return (host, c['port'])

def _cot_status():
    from app.services import cot_relay
    return cot_relay.relay.status() if cot_relay.relay else None


def _check(body, partial=False):
    clean = {}
    if 'stream' in body or not partial:
        s = (body.get('stream') or '').strip()
        if not _NAME_RE.match(s):
            return None, 'Choose which feed to send.'
        clean['stream'] = s
    if 'url' in body or not partial:
        url, err = _validate_url(body.get('url'))
        if err:
            return None, err
        clean['url'] = url
    if 'enabled' in body:
        clean['enabled'] = bool(body.get('enabled'))
    if 'packaging' in body:
        clean['packaging'] = 'plain' if body.get('packaging') == 'plain' else 'ts'
    if 'name' in body:
        clean['name'] = str(body.get('name') or '').strip()[:80]
    return clean, None


def remove_outputs_for_feed(feed):
    """A feed was deleted: drop every output that sends it (hand-made and automatic)."""
    with _auto_lock:
        _feed_seen.pop(feed, None)
    with _reg_lock:
        gone = [o for o in _outputs.values() if o.cfg['stream'] == feed]
        for o in gone:
            _outputs.pop(o.id, None)
        if any(not o.cfg.get('auto') for o in gone):
            _save()
    for o in gone:
        o.stop()
        logger.info('Removed output %s -> %s (feed deleted)', o.cfg['stream'], redact(o.cfg['url']))
    if gone:
        audit_log('outputs_removed', f'{len(gone)} output(s) for deleted feed {feed}', user='system')
    return len(gone)


# --- API -------------------------------------------------------------------------
@outputs_bp.route('/api/outputs', methods=['GET'])
def list_outputs():
    start_outputs()
    with _reg_lock:
        return jsonify([o.to_json() for o in _outputs.values()])


@outputs_bp.route('/api/outputs', methods=['POST'])
def create_output():
    start_outputs()
    clean, err = _check(request.get_json(silent=True) or {})
    if err:
        return jsonify({'error': err}), 400
    with _reg_lock:
        if any(o.cfg['stream'] == clean['stream'] and o.cfg['url'] == clean['url'] for o in _outputs.values()):
            return jsonify({'error': 'That feed is already being sent to that address.'}), 409
        cfg = {'id': uuid.uuid4().hex[:10], 'name': clean.get('name', ''), 'stream': clean['stream'],
               'url': clean['url'], 'enabled': clean.get('enabled', True),
               'packaging': clean.get('packaging', 'ts')}
        o = _Output(cfg)
        _outputs[o.id] = o
        _save()
    if cfg['enabled']:
        o.start()
    audit_log('output_created', f"{cfg['stream']} -> {redact(cfg['url'])}")
    return jsonify(o.to_json()), 201


@outputs_bp.route('/api/outputs/<oid>', methods=['PUT'])
def update_output(oid):
    start_outputs()
    clean, err = _check(request.get_json(silent=True) or {}, partial=True)
    if err:
        return jsonify({'error': err}), 400
    with _reg_lock:
        o = _outputs.get(oid)
        if not o:
            return jsonify({'error': 'Not found'}), 404
        if o.cfg.get('auto') and set(clean) - {'enabled'}:
            return jsonify({'error': 'This is an automatic upstream push. Change it under "Upstream server".'}), 400
        restart = any(k in clean and clean[k] != o.cfg.get(k) for k in ('stream', 'url', 'packaging'))
        was_on = bool(o.cfg.get('enabled'))
        o.cfg.update(clean)
        _save()
    now_on = bool(o.cfg.get('enabled'))
    if was_on and (not now_on or restart):
        o.stop()
    if now_on and (not was_on or restart):
        o.restarts = 0
        o.last_error = None
        o.start()
    audit_log('output_updated', f"{o.cfg['stream']} -> {redact(o.cfg['url'])} ({'on' if now_on else 'off'})")
    return jsonify(o.to_json())


@outputs_bp.route('/api/outputs/<oid>', methods=['DELETE'])
def delete_output(oid):
    with _reg_lock:
        o = _outputs.get(oid)
        if not o:
            return jsonify({'error': 'Not found'}), 404
        if o.cfg.get('auto'):
            return jsonify({'error': 'This is an automatic upstream push. Change it under "Upstream server".'}), 400
        _outputs.pop(oid, None)
        _save()
    o.stop()
    audit_log('output_deleted', f"{o.cfg['stream']} -> {redact(o.cfg['url'])}")
    return jsonify({'status': 'deleted'})


# --- automatic push of every feed to one upstream ("parent") server ---------------
# Every feed is pushed to rtsp://SERVER/FEED/group/GROUP (video + KLV as MPEG-TS).
# Settings live in DATA_DIR/upstream.json. These outputs are not saved in
# outputs.json; they are rebuilt from the feed list. Switching one off only lasts
# until the app restarts.
_UPSTREAM_FILE = os.path.join(DATA_DIR, 'upstream.json')
_HOST_RE = re.compile(r'^[A-Za-z0-9.\-]{1,253}(:\d{1,5})?$|^\[[0-9A-Fa-f:]+\](:\d{1,5})?$')
_upstream = None            # {'server', 'group', 'enabled'}
_prompt_dismissed = False   # "Not now" lasts until the app restarts
_feed_seen = {}             # feed -> last time MediaMTX listed it
_auto_lock = threading.Lock()


def _load_upstream():
    try:
        with open(_UPSTREAM_FILE, encoding='utf-8') as f:
            d = json.load(f)
        if d.get('server') and d.get('group'):
            try:
                cot_port = int(d.get('cot_port') or 8087)
            except (TypeError, ValueError):
                cot_port = 8087
            return {'server': d['server'], 'group': d['group'], 'enabled': bool(d.get('enabled', True)),
                    'cot_enabled': bool(d.get('cot_enabled', True)), 'cot_port': cot_port}
    except FileNotFoundError:
        pass
    except Exception:
        logger.exception('Could not read %s', _UPSTREAM_FILE)
    return None


def _auto_url(feed):
    return f"rtsp://{_upstream['server']}/{feed}/group/{_upstream['group']}"


def _list_feeds():
    r = requests.get(f'{MEDIAMTX_API_URL}/v3/paths/list', timeout=3)
    r.raise_for_status()
    return [i['name'] for i in r.json().get('items', []) if _NAME_RE.match(i.get('name', ''))]


def _sync_auto(feeds=None):
    """Make the automatic outputs match the feed list and upstream settings."""
    with _auto_lock:
        now = time.time()
        if feeds is not None:
            for f in feeds:
                _feed_seen[f] = now
        on = bool(_upstream and _upstream.get('enabled'))
        # keep a feed for a minute after it disappears, so a blip doesn't churn
        wanted = {f for f, t in _feed_seen.items() if now - t < 60} if on else set()
        to_stop, to_start = [], []
        with _reg_lock:
            manual = {(o.cfg['stream'], o.cfg['url']) for o in _outputs.values() if not o.cfg.get('auto')}
            for oid, o in list(_outputs.items()):
                if not o.cfg.get('auto'):
                    continue
                f = o.cfg['stream']
                if f not in wanted or o.cfg['url'] != _auto_url(f) or (f, o.cfg['url']) in manual:
                    _outputs.pop(oid)
                    to_stop.append(o)
            have = {o.cfg['stream'] for o in _outputs.values() if o.cfg.get('auto')}
            for f in sorted(wanted - have):
                url = _auto_url(f)
                if (f, url) in manual:
                    continue   # already sent there by a hand-made output
                o = _Output({'id': f'auto-{f}', 'name': '', 'stream': f, 'url': url,
                             'enabled': True, 'packaging': 'ts', 'auto': True})
                _outputs[o.id] = o
                to_start.append(o)
    for o in to_stop:
        o.stop()
    for o in to_start:
        logger.info('Auto-push %s -> %s', o.cfg['stream'], redact(o.cfg['url']))
        o.start()


def _auto_loop():
    global _upstream
    _upstream = _load_upstream()
    while True:
        try:
            _sync_auto(_list_feeds())
        except Exception as e:
            logger.debug('Auto-push feed check failed: %s', e)
        time.sleep(5)


def _upstream_json():
    u = _upstream or {}
    with _reg_lock:
        autos = [o for o in _outputs.values() if o.cfg.get('auto')]
    return {
        'configured': bool(_upstream),
        'server': u.get('server', ''),
        'group': u.get('group', ''),
        'enabled': bool(u.get('enabled')),
        'prompt': not _upstream and not _prompt_dismissed,
        'example': f"rtsp://{u.get('server') or 'SERVER'}/FEEDNAME/group/{u.get('group') or 'GROUP'}",
        'feeds_sending': sum(1 for o in autos if o.cfg.get('enabled') and o.state == 'sending'),
        'feeds_total': len(autos),
        'cot_enabled': _cot_cfg()['enabled'],
        'cot_port': _cot_cfg()['port'],
        'cot_tls': _cot_cfg()['tls'],
        'cot': _cot_summary(),
    }


def _cot_summary():
    s = _cot_status()
    if not s:
        return None
    return {k: s[k] for k in ('listening', 'listen_port', 'tcp', 'udp', 'listen_error', 'upstream',
                              'received', 'forwarded', 'dropped', 'queued', 'limited', 'refused')} | {
        'senders': len(s['tcp_clients']) + len(s['udp_senders']),
        'last': s['recent'][0] if s['recent'] else None}


@outputs_bp.route('/api/upstream', methods=['GET'])
def get_upstream():
    start_outputs()
    return jsonify(_upstream_json())


@outputs_bp.route('/api/upstream', methods=['PUT'])
def set_upstream():
    global _upstream
    start_outputs()
    body = request.get_json(silent=True) or {}
    server = str(body.get('server') or '').strip()
    for pre in ('rtsp://', 'RTSP://'):
        if server.startswith(pre):
            server = server[len(pre):]
    server = server.strip('/')
    group = str(body.get('group') or '').strip()
    enabled = bool(body.get('enabled', True))
    if not server or not _HOST_RE.match(server):
        return jsonify({'error': 'Enter the upstream server address, e.g. 10.1.2.3 (add :port if it is not 554).'}), 400
    if not _NAME_RE.match(group):
        return jsonify({'error': 'Enter a group name using letters, numbers, - _ or . only.'}), 400
    prev = _cot_cfg()
    cot_enabled = bool(body.get('cot_enabled', prev['enabled']))
    try:
        cot_port = int(body.get('cot_port', prev['port']) or 8087)
    except (TypeError, ValueError):
        cot_port = 0
    if not 1 <= cot_port <= 65535:
        return jsonify({'error': 'The CoT port must be a number from 1 to 65535 (usually 8087).'}), 400
    rec = {'server': server, 'group': group, 'enabled': enabled,
           'cot_enabled': cot_enabled, 'cot_port': cot_port}
    os.makedirs(DATA_DIR, exist_ok=True)
    write_private(_UPSTREAM_FILE, json.dumps(rec, indent=2))
    _upstream = rec
    try:
        feeds = _list_feeds()
    except Exception:
        feeds = None
    _sync_auto(feeds)
    _save_cot(dict(prev, enabled=cot_enabled, port=cot_port))
    audit_log('upstream_set', f"rtsp://{server}/<feed>/group/{group} ({'on' if enabled else 'off'}); "
                              f"CoT {'-> port ' + str(cot_port) if cot_enabled else 'off'}")
    return jsonify(_upstream_json())


@outputs_bp.route('/api/cot', methods=['GET'])
def cot_status():
    """CoT relay details: who is sending, the upstream connection, recent messages."""
    start_outputs()
    return jsonify(_cot_status() or {'listening': False})


@outputs_bp.route('/api/cot/messages', methods=['GET'])
def cot_messages():
    start_outputs()
    from app.services import cot_relay
    after = request.args.get('after', type=int)
    limit = max(1, min(request.args.get('limit', 300, type=int), 1000))
    return jsonify(dict(cot_relay.relay.messages(after, limit), status=_cot_summary()))


@outputs_bp.route('/api/cot/messages/<int:mid>', methods=['GET'])
def cot_message(mid):
    start_outputs()
    from app.services import cot_relay
    m = cot_relay.relay.message(mid)
    if not m:
        return jsonify({'error': 'This message is no longer kept. Only the most recent ones are.'}), 404
    return jsonify(m)


def _cot_settings_json():
    from app.services import cot_tls
    return dict(_cot_cfg(), upstream_server=(_upstream or {}).get('server', ''), certs=cot_tls.describe())


@outputs_bp.route('/api/cot/settings', methods=['GET'])
def get_cot_settings():
    start_outputs()
    return jsonify(_cot_settings_json())


@outputs_bp.route('/api/cot/settings', methods=['PUT'])
def set_cot_settings():
    start_outputs()
    body = request.get_json(silent=True) or {}
    cfg = dict(_cot_cfg())
    if 'server' in body:
        cfg['server'] = str(body['server'] or '').strip()
        if cfg['server'] and (':' in cfg['server'] and not cfg['server'].startswith('[')
                              or not _HOST_RE.match(cfg['server'])):
            return jsonify({'error': 'Enter just the TAK Server address, e.g. 10.1.2.3 or tak.example.com. '
                                     'The port goes in its own box.'}), 400
    for k in ('enabled', 'tls', 'check_name', 'limit'):
        if k in body:
            cfg[k] = bool(body[k])
    if 'port' in body:
        try:
            cfg['port'] = int(body['port'])
        except (TypeError, ValueError):
            cfg['port'] = 0
        if not 1 <= cfg['port'] <= 65535:
            return jsonify({'error': 'The port must be a number from 1 to 65535.'}), 400
    if 'allow' in body:
        from app.services.cot_relay import parse_allowed
        allow = body['allow']
        if not isinstance(allow, list) or len(allow) > 500:
            return jsonify({'error': 'The list of senders is not valid.'}), 400
        allow = [a for a in (str(x).strip() for x in allow) if a]
        try:
            parse_allowed(allow)
        except ValueError as e:
            return jsonify({'error': f'"{str(e)[:60]}" is not an address. Use 10.1.2.3, 10.1.2.0/24 or '
                                     f'10.1.2.10-10.1.2.20, one on each line.'}), 400
        cfg['allow'] = allow
    if cfg['limit'] and not cfg['allow']:
        return jsonify({'error': 'Enter at least one address that may send CoT, or switch the limit off.'}), 400
    _save_cot(cfg)
    audit_log('cot_senders', f"only from {', '.join(cfg['allow'])[:300]}" if cfg['limit'] else 'from everybody')
    audit_log('cot_settings', f"CoT to {cfg['server'] or 'upstream server'}:{cfg['port']} "
                              f"({'TLS' if cfg['tls'] else 'plain TCP'}, {'on' if cfg['enabled'] else 'off'})")
    return jsonify(_cot_settings_json())


@outputs_bp.route('/api/cot/cert/<kind>', methods=['POST', 'DELETE'])
def cot_cert(kind):
    start_outputs()
    from app.services import cot_tls
    if kind not in ('ca', 'client'):
        return jsonify({'error': 'Not found'}), 404
    if request.method == 'DELETE':
        cot_tls.remove(kind)
        audit_log('cot_cert_removed', kind)
    else:
        up, key = request.files.get('file'), request.files.get('key')
        data = up.read(cot_tls.MAX_FILE + 1) if up else b''
        password = request.form.get('password', '')
        try:
            if kind == 'ca':
                d = cot_tls.import_ca(data, password)
            else:
                d = cot_tls.import_client(data, password, key.read(cot_tls.MAX_FILE + 1) if key else None)
        except cot_tls.CertError as e:
            return jsonify({'error': str(e)}), 400
        audit_log('cot_cert_saved', f"{kind}: {d['name']}")
    _nudge_cot()
    return jsonify(_cot_settings_json())


@outputs_bp.route('/api/upstream/dismiss', methods=['POST'])
def dismiss_upstream_prompt():
    global _prompt_dismissed
    _prompt_dismissed = True
    return jsonify(_upstream_json())