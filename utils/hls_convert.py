"""
Converts one feed to H.264 for browsers (the FEED_hls addresses).

MediaMTX starts this when somebody opens FEED_hls. Anyone who can reach the video
ports can do that with any name, so a conversion only runs when
  - FEED is really receiving video, and is not itself a conversion, and
  - fewer than HLS_CONVERT_MAX (default 4) conversions are running.
It stops IDLE_STOP seconds after the last viewer left. (MediaMTX would keep it running
for ever, because its own HLS packager counts as a viewer.)
"""
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

API = os.environ.get('MEDIAMTX_API_URL', 'http://127.0.0.1:8889').replace('//localhost', '//127.0.0.1')
RTSP_PORT = os.environ.get('RTSP_PORT', '8554')
try:
    MAX = max(1, int(os.environ.get('HLS_CONVERT_MAX', '4')))
except ValueError:
    MAX = 4
IDLE_STOP = 30


def refuse(why):
    print(f'conversion not started: {why}', file=sys.stderr)
    sys.exit(1)


def path_info(name):
    """What MediaMTX knows about one path ({} when it is not there)."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f'{API}/v3/paths/get/{urllib.parse.quote(name)}', timeout=3) as r:
            return json.load(r)
    except Exception:
        return {}


def take_slot():
    """One of MAX lock files. The lock goes away by itself when the process ends."""
    folder = os.path.join(os.environ.get('DATA_DIR') or tempfile.gettempdir(), 'convert-slots')
    os.makedirs(folder, exist_ok=True)
    for i in range(MAX):
        f = open(os.path.join(folder, f'slot{i}'), 'a+')
        try:
            if os.name == 'nt':
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            f.close()
    return None


def main():
    out = os.environ.get('MTX_PATH', '')
    if not re.fullmatch(r'[A-Za-z0-9_./-]{1,128}', out) or not out.endswith('_hls'):
        refuse('not a conversion name')
    feed = out[:-len('_hls')]
    if not feed or feed.endswith('_hls'):
        refuse('a conversion cannot be converted again')
    if not path_info(feed).get('ready'):
        refuse(f'{feed} is not receiving video')
    slot = take_slot()
    if slot is None:
        refuse(f'{MAX} conversions are already running')

    base = f'rtsp://127.0.0.1:{RTSP_PORT}/'
    cmd = ['ffmpeg', '-nostdin', '-loglevel', 'warning', '-rtsp_transport', 'tcp',
           '-analyzeduration', '2000000', '-probesize', '2000000', '-i', base + feed,
           '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-profile:v', 'baseline',
           '-level', '3.1', '-pix_fmt', 'yuv420p', '-b:v', '2M', '-maxrate', '2.5M', '-bufsize', '5M',
           '-g', '30', '-keyint_min', '30', '-sc_threshold', '0',
           '-c:a', 'aac', '-b:a', '128k', '-ar', '48000', '-ac', '2',
           '-err_detect', 'ignore_err', '-fflags', '+genpts+discardcorrupt',
           '-f', 'rtsp', '-rtsp_transport', 'tcp', base + out]
    end_with_this_process()
    last_viewer = time.monotonic()
    while time.monotonic() - last_viewer < IDLE_STOP:
        ffmpeg = subprocess.Popen(cmd)
        try:
            while ffmpeg.poll() is None and time.monotonic() - last_viewer < IDLE_STOP:
                time.sleep(3)
                if path_info(out).get('readers'):
                    last_viewer = time.monotonic()
        finally:
            if ffmpeg.poll() is None:
                ffmpeg.terminate()
                ffmpeg.wait()
        time.sleep(1)                               # the feed dropped out: try again while somebody watches


def end_with_this_process():
    """However this process ends, FFmpeg must never be left behind."""
    if os.name != 'nt':
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, lambda *_: sys.exit(0))
        return
    import ctypes
    from ctypes import wintypes as w

    class Basic(ctypes.Structure):
        _fields_ = [('a', ctypes.c_int64), ('b', ctypes.c_int64), ('flags', w.DWORD), ('c', ctypes.c_size_t),
                    ('d', ctypes.c_size_t), ('e', w.DWORD), ('f', ctypes.c_size_t), ('g', w.DWORD), ('h', w.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [('basic', Basic), ('io', ctypes.c_uint64 * 6), ('m', ctypes.c_size_t * 4)]

    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateJobObjectW.restype = w.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
    k.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    k.GetCurrentProcess.restype = w.HANDLE
    job = k.CreateJobObjectW(None, None)
    info = Extended()
    info.basic.flags = 0x2000                       # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    k.AssignProcessToJobObject(job, k.GetCurrentProcess())     # FFmpeg joins it automatically


if __name__ == '__main__':
    main()
