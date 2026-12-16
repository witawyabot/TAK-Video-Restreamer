"""
Writes the configuration MediaMTX really runs with, from the editable mediaMTX.yml.

    python mediamtx_runtime.py SOURCE.yml RUNTIME.yml

Used by run-local.ps1, run-local.sh and docker/start.sh on every start, so an older
mediaMTX.yml (which an update keeps, because it holds the feeds) gets these too:
  - folders of this installation instead of /opt/app/...
  - control API reachable from this computer only; MoQ (not used) off
  - FEED_hls conversions started through hls_convert.py
  - the SRT passphrase from the Settings page, when encryption is on
"""
import json
import os
import re
import sys


# Characters that need no encoding in an address, so it works in every program
SRT_PASSPHRASE_RE = re.compile(r'[A-Za-z0-9_.~-]{10,79}')


def srt_passphrase(data_dir):
    """The passphrase every SRT sender and viewer needs, or '' when encryption is off."""
    try:
        with open(os.path.join(data_dir, 'srt_settings.json'), encoding='utf-8') as f:
            s = json.load(f)
        p = s.get('passphrase') or ''
        if s.get('encryption') is True and isinstance(p, str) and SRT_PASSPHRASE_RE.fullmatch(p):
            return p
    except (OSError, ValueError, AttributeError):
        pass
    return ''


def set_top(cfg, key, value):
    """Set a top-level setting, adding it when it is missing."""
    line = f'{key}: {value}'
    new, n = re.subn(rf'(?m)^{key}:.*$', lambda m: line, cfg)
    return new if n else f'{line}\n{cfg}'


def set_default(cfg, key, value):
    """Set a setting in pathDefaults."""
    line = f'  {key}: {value}'
    new, n = re.subn(rf'(?m)^  {key}:.*$', lambda m: line, cfg)
    if n:
        return new
    new, n = re.subn(r'(?m)^pathDefaults:[ \t]*$', lambda m: m.group(0) + '\n' + line, cfg)
    return new if n else cfg.rstrip('\n') + f'\npathDefaults:\n{line}\n'


def build(cfg, env, python, here):
    cfg = cfg.lstrip('﻿').replace('\r\n', '\n')
    for old, var in (('/opt/app/streams', 'STREAMS_DIR'), ('/opt/app/certs', 'ACTIVE_CERTS_DIR'),
                     ('/opt/app/data', 'DATA_DIR')):
        if env.get(var):
            cfg = cfg.replace(old, env[var].replace('\\', '/'))

    api = re.search(r':(\d+)/?$', env.get('MEDIAMTX_API_URL', ''))
    cfg = set_top(cfg, 'apiAddress', f"127.0.0.1:{api.group(1) if api else '8889'}")
    cfg = set_top(cfg, 'moq', 'no')

    # The old direct FFmpeg command, or the placeholder in the current file
    helper = os.path.join(here, 'hls_convert.py').replace('\\', '/')
    command = f'"{python.replace(chr(92), "/")}" -I "{helper}"'
    cfg = re.sub(r'(?m)^([ \t]+)runOnDemand:[ \t]*(?:ffmpeg .*\$MTX_PATH|.*hls_convert\.py.*)$',
                 lambda m: f'{m.group(1)}runOnDemand: {json.dumps(command, ensure_ascii=False)}', cfg)

    # The helper restarts FFmpeg itself, and has to be able to stop for good
    cfg = re.sub(r'(hls_convert\.py[^\n]*\n(?:[ \t]+runOnDemand(?!Restart)\w+:[^\n]*\n)*[ \t]+runOnDemandRestart:)[^\n]*',
                 r'\1 no', cfg)

    secret = srt_passphrase(env.get('DATA_DIR', ''))
    for key in ('srtPublishPassphrase', 'srtReadPassphrase'):
        if secret:
            cfg = set_default(cfg, key, json.dumps(secret))

    certs = env.get('ACTIVE_CERTS_DIR', '/opt/app/certs')
    if not all(os.path.isfile(os.path.join(certs, f)) for f in ('server.crt', 'server.key')):
        print('No TLS certificate - RTSPS disabled.')
        cfg = set_top(cfg, 'rtspEncryption', '"no"')
        cfg = re.sub(r'(?m)^(rtspServer(?:Cert|Key):.*)$', r'# \1 (disabled - no certs)', cfg)
    return cfg


def main():
    src, dst = sys.argv[1:3]
    with open(src, encoding='utf-8') as f:
        cfg = f.read()
    cfg = build(cfg, os.environ, sys.executable, os.path.dirname(os.path.abspath(__file__)))
    # It can hold the SRT passphrase: only this account may read it
    try:
        os.remove(dst)
    except FileNotFoundError:
        pass
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
        f.write(cfg)


if __name__ == '__main__':
    main()
