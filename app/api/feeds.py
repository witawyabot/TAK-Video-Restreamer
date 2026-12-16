"""
Multicast / UDP ingest feed management.

Lets the web UI edit the feeds that MediaMTX ingests from UDP MPEG-TS
(multicast group or plain UDP listen), the network interface each one
listens on, and the stream name each one is published under.

Feeds live in the block between "# BEGIN MULTICAST PATHS" and
"# END MULTICAST PATHS" in mediaMTX.yml (the same block setup.ps1 and
configure-multicast.ps1 edit). Saving rewrites that block so the change
survives a restart, and pushes the change to the running MediaMTX through
its config API so no restart is needed.
"""
from flask import Blueprint, request, jsonify
import json
import logging
import os
import platform
import re
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import quote, unquote

from app.config import MEDIAMTX_API_URL
from app.services.mediamtx import MediaMTXClient
from app.auth import audit_log

logger = logging.getLogger(__name__)

feeds_bp = Blueprint('feeds', __name__)

_BLOCK_RE = re.compile(
    r'^([ \t]*)# BEGIN MULTICAST PATHS\r?\n.*?^[ \t]*# END MULTICAST PATHS',
    re.M | re.S)
_FEED_RE = re.compile(
    r'^[ \t]+(?P<name>[A-Za-z0-9_.\-]+):[ \t]*\r?\n'
    r'[ \t]+source:[ \t]*udp\+mpegts://(?P<addr>[\d.]+):(?P<port>\d+)(?P<query>\?\S*)?',
    re.M)
_NAME_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,64}$')
_IP_RE = re.compile(r'^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$')
_NIC_RE = re.compile(r'^[^\r\n\t?&#=]{1,64}$')

# Ports the restreamer itself listens on (see mediaMTX.yml / run-local.ps1)
_RESERVED_PORTS = {8554, 8555, 8000, 8001, 8002, 8003, 8004, 8005, 8006, 8007,
                   8888, 8889, 8890, 8892, 1935, 3000}

_iface_cache = {'at': 0.0, 'items': []}

# One shared client: its keep-alive connection avoids a ~2 s "localhost"
# (IPv6 then IPv4) connect delay on Windows for every request.
_client = MediaMTXClient(MEDIAMTX_API_URL.replace('//localhost', '//127.0.0.1'))


# --- mediaMTX.yml ------------------------------------------------------------

def _config_file():
    """Locate the project's mediaMTX.yml (the copy that is re-read on every start)."""
    env = os.environ.get('MEDIAMTX_CONFIG_FILE')
    if env:
        return env
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for name in ('mediaMTX.yml', 'mediamtx.yml'):
        p = os.path.join(root, name)
        if os.path.isfile(p):
            return p
    return os.path.join(root, 'mediaMTX.yml')


def _read_config():
    with open(_config_file(), 'r', encoding='utf-8', newline='') as f:
        return f.read()


def _parse_feeds(cfg_text):
    m = _BLOCK_RE.search(cfg_text)
    if not m:
        raise ValueError("mediaMTX.yml has no '# BEGIN MULTICAST PATHS' / '# END MULTICAST PATHS' block")
    feeds = []
    for f in _FEED_RE.finditer(m.group(0)):
        params = {}
        for part in (f.group('query') or '').lstrip('?').split('&'):
            if '=' in part:
                k, v = part.split('=', 1)
                params[k] = unquote(v)
        feeds.append({
            'name': f.group('name'),
            'address': f.group('addr'),
            'port': int(f.group('port')),
            'interface': params.get('interface', ''),
            'source_filter': params.get('source', ''),
        })
    return feeds


def _source_url(feed):
    url = f"udp+mpegts://{feed['address']}:{feed['port']}"
    params = []
    if feed.get('interface'):
        params.append('interface=' + quote(feed['interface'], safe=''))
    if feed.get('source_filter'):
        params.append('source=' + quote(feed['source_filter'], safe=''))
    return url + ('?' + '&'.join(params) if params else '')


def _write_feeds(feeds):
    """Rewrite the multicast block in mediaMTX.yml (atomic replace)."""
    path = _config_file()
    cfg = _read_config()
    m = _BLOCK_RE.search(cfg)
    if not m:
        raise ValueError("mediaMTX.yml has no multicast block markers")
    nl = '\r\n' if '\r\n' in m.group(0) else '\n'
    lines = ['  # BEGIN MULTICAST PATHS']
    for f in feeds:
        lines.append(f"  {f['name']}:")
        lines.append(f"    source: {_source_url(f)}")
    lines.append('  # END MULTICAST PATHS')
    block = nl.join(lines)
    new_cfg = cfg[:m.start()] + block + cfg[m.end():]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.mediamtx-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:   # UTF-8, no BOM
            f.write(new_cfg)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


# --- validation --------------------------------------------------------------

def _validate(raw_feeds):
    """Return (clean_feeds, error). error is None when everything is valid."""
    if not isinstance(raw_feeds, list):
        return None, 'feeds must be a list'
    if len(raw_feeds) > 64:
        return None, 'Too many feeds (max 64)'
    clean, names, endpoints = [], set(), set()
    for i, rf in enumerate(raw_feeds, 1):
        if not isinstance(rf, dict):
            return None, f'Feed {i}: invalid entry'
        name = str(rf.get('name', '')).strip()
        address = str(rf.get('address', '')).strip()
        nic = str(rf.get('interface', '') or '').strip()
        src = str(rf.get('source_filter', '') or '').strip()
        label = f"Feed {i}" + (f" ({name})" if name else '')

        if not _NAME_RE.match(name):
            return None, f'{label}: name may only contain letters, numbers, - _ and . (max 64)'
        if name.endswith('_hls'):
            return None, f'{label}: names ending in _hls are reserved by the app'
        if name.lower() in names:
            return None, f'{label}: name is used more than once'
        names.add(name.lower())

        m = _IP_RE.match(address)
        if not m or any(int(o) > 255 for o in m.groups()):
            return None, f'{label}: address must be an IPv4 address, e.g. 239.1.1.1'
        first = int(m.group(1))
        is_multicast = 224 <= first <= 239
        if not is_multicast and address != '0.0.0.0':
            return None, (f'{label}: address must be a multicast group (224.0.0.0 - 239.255.255.255), '
                          f'or 0.0.0.0 to receive plain (unicast) UDP sent to this PC')

        try:
            port = int(rf.get('port'))
        except (TypeError, ValueError):
            return None, f'{label}: port must be a number'
        if not 1 <= port <= 65535:
            return None, f'{label}: port must be 1-65535'
        if port in _RESERVED_PORTS:
            return None, f'{label}: port {port} is already used by the restreamer itself'
        if (address, port) in endpoints:
            return None, f'{label}: {address}:{port} is used more than once'
        endpoints.add((address, port))

        if nic and not _NIC_RE.match(nic):
            return None, f'{label}: invalid interface name'
        if not is_multicast:
            nic = ''          # interface only applies to joining a multicast group
        if src and not _IP_RE.match(src):
            return None, f'{label}: source filter must be an IPv4 address'

        clean.append({'name': name, 'address': address, 'port': port,
                      'interface': nic, 'source_filter': src})
    return clean, None


# --- network interfaces ------------------------------------------------------

def _list_interfaces():
    """Network adapters that are up, as [{name, ip, description}].

    Asking Windows takes a second or two, so it is done on a background
    thread and the last known list is returned straight away - a request
    never waits on it (the web server handles one request at a time).
    """
    if time.time() - _iface_cache['at'] > 30 and not _iface_cache.get('busy'):
        _iface_cache['busy'] = True
        threading.Thread(target=_refresh_interfaces, daemon=True).start()
    return _iface_cache['items']


def _refresh_interfaces():
    try:
        _iface_cache['items'] = _query_interfaces()
    finally:
        _iface_cache['at'] = time.time()
        _iface_cache['busy'] = False


def _query_interfaces():
    items = []
    try:
        if platform.system() == 'Windows':
            ps = ("@(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object Status -eq 'Up' | Sort-Object Name | "
                  "ForEach-Object { [pscustomobject]@{ name=$_.Name; description=$_.InterfaceDescription; "
                  "ip=[string](Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 "
                  "-ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress } }) | ConvertTo-Json -Compress")
            out = subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps],
                capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout.strip()
            data = json.loads(out) if out else []
            if isinstance(data, dict):
                data = [data]
            items = [{'name': d.get('name', ''), 'ip': d.get('ip') or '',
                      'description': d.get('description') or ''} for d in data if d.get('name')]
        else:
            # Linux: "ip -o -4 addr show up" -> "2: eth0    inet 192.168.1.5/24 ..."
            ips = {}
            try:
                out = subprocess.run(['ip', '-o', '-4', 'addr', 'show', 'up'],
                                     capture_output=True, text=True, timeout=5).stdout
                for line in out.splitlines():
                    parts = line.split()
                    if len(parts) >= 4 and parts[2] == 'inet':
                        ips.setdefault(parts[1].split('@')[0], parts[3].split('/')[0])
            except Exception:
                pass
            names = [n for _, n in socket.if_nameindex()]
            items = [{'name': n, 'ip': ips.get(n, ''), 'description': ''}
                     for n in names
                     if n != 'lo' and not n.startswith(('veth', 'docker', 'br-'))]
            items.sort(key=lambda d: (not d['ip'], d['name']))
    except Exception as e:
        logger.warning(f"Could not list network interfaces: {e}")
    return items


_list_interfaces()   # warm the cache at startup so the first page load has the adapter list


# --- live MediaMTX state -----------------------------------------------------

def _live_ready_map(client):
    """{path name: ready bool} from the running MediaMTX, or None if unreachable."""
    data = client.list_paths(timeout=3)
    if data is None:
        return None
    return {p.get('name'): bool(p.get('ready')) for p in data.get('items', [])}


def _apply_live(client, old_feeds, new_feeds):
    """Push the change to the running MediaMTX. Returns a list of problems (empty = ok)."""
    problems = []
    new_names = {f['name'] for f in new_feeds}
    old_by_name = {f['name']: f for f in old_feeds}
    for f in old_feeds:
        if f['name'] not in new_names:
            if not client.delete_path(f['name']):
                logger.info(f"Feed path {f['name']} was not present in MediaMTX (nothing to remove)")
    for f in new_feeds:
        prev = old_by_name.get(f['name'])
        if prev and _source_url(prev) == _source_url(f):
            continue    # unchanged - don't interrupt a feed that is already running
        if not client.add_path(f['name'], {'source': _source_url(f)}):
            problems.append(f"{f['name']}: MediaMTX rejected the change")
    return problems


def _cleanup_removed(names):
    """Stop what still uses a deleted feed: push outputs and the web player's transcoder."""
    for name in names:
        try:
            from app.api.outputs import remove_outputs_for_feed
            remove_outputs_for_feed(name)
        except Exception as e:
            logger.warning(f"Could not remove outputs for deleted feed {name}: {e}")
        try:
            from app.services.abr import abr_manager
            abr_manager.stop(name)
        except Exception as e:
            logger.debug(f"ABR stop for {name}: {e}")


# --- routes ------------------------------------------------------------------

@feeds_bp.route('/api/feeds', methods=['GET'])
def get_feeds():
    try:
        feeds = _parse_feeds(_read_config())
    except Exception as e:
        logger.error(f"Error reading feeds: {e}")
        return jsonify({'error': f'Could not read mediaMTX.yml: {e}'}), 500
    ready = _live_ready_map(_client)
    for f in feeds:
        f['status'] = 'unknown' if ready is None else ('receiving' if ready.get(f['name']) else 'waiting')
    return jsonify({
        'feeds': feeds,
        'interfaces': _list_interfaces(),
        'mediamtx_reachable': ready is not None,
        'writable': os.access(_config_file(), os.W_OK),
    })


@feeds_bp.route('/api/feeds', methods=['PUT'])
def save_feeds():
    body = request.get_json(silent=True) or {}
    feeds, err = _validate(body.get('feeds'))
    if err:
        return jsonify({'error': err}), 400
    try:
        old = _parse_feeds(_read_config())
    except Exception as e:
        return jsonify({'error': f'Could not read mediaMTX.yml: {e}'}), 500

    saved, save_error = True, None
    try:
        _write_feeds(feeds)
    except Exception as e:
        saved, save_error = False, str(e)
        logger.error(f"Could not write mediaMTX.yml: {e}")

    problems = _apply_live(_client, old, feeds)
    _cleanup_removed({x['name'] for x in old} - {x['name'] for x in feeds})
    summary = ', '.join(f"{f['name']}={_source_url(f)}" for f in feeds) or '(none)'
    logger.info(f"Ingest feeds updated: {summary}")
    try:
        audit_log('feeds_updated', summary)
    except Exception:
        pass

    if not saved and problems:
        return jsonify({'error': f'Nothing was changed: {save_error}; ' + '; '.join(problems)}), 500
    return jsonify({
        'success': True,
        'feeds': feeds,
        'saved_to_file': saved,
        'save_error': save_error,
        'live_problems': problems,
    })
