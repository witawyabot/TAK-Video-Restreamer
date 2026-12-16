"""
VPN manager for the Linux / Raspberry Pi (Docker) install.

The web page (app/api/vpn.py) saves the VPN settings the user pasted into
DATA_DIR/vpn/. This agent runs in its own small container ("vpn" in
docker-compose.yml) that is allowed to create network adapters on the host,
reads those settings, starts or stops the VPN clients, and writes what is
happening to DATA_DIR/vpn/status.json for the web page to show.

Keeping it separate means the web server itself never needs the extra
network permissions.

Supported:
  wireguard   a wg-quick .conf file            -> adapter "takwg0"
  openvpn     an .ovpn profile (+ user/pass)   -> tun adapter
  zerotier    a 16-character network ID         -> zt... adapter
  warp        a Cloudflare WARP mdm.xml file     -> CloudflareWARP adapter

Run:  python vpn_agent.py
The helper functions (sanitize_*, paths) are also used by the web server, so
importing this module must not start anything.
"""
import collections
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

DATA_DIR = os.environ.get('DATA_DIR', '/opt/app/data')
VPN_DIR = os.path.join(DATA_DIR, 'vpn')
STATE_FILE = os.path.join(VPN_DIR, 'state.json')
STATUS_FILE = os.path.join(VPN_DIR, 'status.json')
RUN_DIR = os.path.join(VPN_DIR, 'run')
ZT_HOME = os.path.join(VPN_DIR, 'zerotier')

KINDS = ('wireguard', 'openvpn', 'zerotier', 'warp')
FILES = {
    'wireguard': os.path.join(VPN_DIR, 'wireguard.conf'),
    'openvpn': os.path.join(VPN_DIR, 'openvpn.ovpn'),
    'openvpn_auth': os.path.join(VPN_DIR, 'openvpn.auth'),
    'zerotier': os.path.join(VPN_DIR, 'zerotier.network'),
    'warp': os.path.join(VPN_DIR, 'warp-mdm.xml'),
}
# Where the Cloudflare WARP client looks for its managed-deployment file
WARP_DIR = os.environ.get('WARP_DIR', '/var/lib/cloudflare-warp')
WG_IFACE = 'takwg0'
MAX_CONFIG = 256 * 1024
ON_LINUX = sys.platform.startswith('linux')


def set_data_dir(data_dir):
    """Point every path at another data folder (the web server passes its own)."""
    global DATA_DIR, VPN_DIR, STATE_FILE, STATUS_FILE, RUN_DIR, ZT_HOME
    DATA_DIR = data_dir
    VPN_DIR = os.path.join(DATA_DIR, 'vpn')
    STATE_FILE = os.path.join(VPN_DIR, 'state.json')
    STATUS_FILE = os.path.join(VPN_DIR, 'status.json')
    RUN_DIR = os.path.join(VPN_DIR, 'run')
    ZT_HOME = os.path.join(VPN_DIR, 'zerotier')
    FILES.update({
        'wireguard': os.path.join(VPN_DIR, 'wireguard.conf'),
        'openvpn': os.path.join(VPN_DIR, 'openvpn.ovpn'),
        'openvpn_auth': os.path.join(VPN_DIR, 'openvpn.auth'),
        'zerotier': os.path.join(VPN_DIR, 'zerotier.network'),
        'warp': os.path.join(VPN_DIR, 'warp-mdm.xml'),
        })


class ConfigError(ValueError):
    """The pasted configuration can't be used; the message is shown to the user."""


# ─────────────────────────────────────────────────────────────── files ──────
def ensure_dir():
    os.makedirs(VPN_DIR, exist_ok=True)
    try:
        os.chmod(VPN_DIR, 0o700)
    except OSError:
        pass


def write_private(path, text):
    """Write a file only root can read (it holds keys), atomically."""
    ensure_dir()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
    os.replace(tmp, path)


def read_text(path):
    try:
        with open(path, encoding='utf-8') as f:
            return f.read()
    except OSError:
        return None


def read_json(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    write_private(path, json.dumps(data, indent=2))


def load_state():
    st = read_json(STATE_FILE, {})
    out = {}
    for k in KINDS:
        v = st.get(k) if isinstance(st.get(k), dict) else {}
        out[k] = {'enabled': bool(v.get('enabled')), 'rev': int(v.get('rev') or 0)}
    return out


# ────────────────────────────────────────────────── config checking ────────
def _clean_text(text):
    if not isinstance(text, str) or not text.strip():
        raise ConfigError('Nothing was pasted.')
    if len(text) > MAX_CONFIG:
        raise ConfigError('That is too large to be a VPN configuration.')
    text = text.replace('\r\n', '\n').replace('\r', '\n').lstrip('﻿')
    if '\x00' in text:
        raise ConfigError('That looks like a binary file, not a configuration file.')
    return text


# Lines that would run commands on the Pi, or need tools the container doesn't have
_WG_DROP = {
    'postup': 'PostUp (runs commands)', 'postdown': 'PostDown (runs commands)',
    'preup': 'PreUp (runs commands)', 'predown': 'PreDown (runs commands)',
    'dns': 'DNS (the Pi keeps its own DNS servers)', 'saveconfig': 'SaveConfig',
}

# Everything else a WireGuard configuration may have, and what its value must look like
_WG_KEY = re.compile(r'[A-Za-z0-9+/]{42,43}={0,2}(\s*#.*)?')
_WG_NETS = re.compile(r'[0-9A-Fa-f.:/,\s]*(#.*)?')
_WG_NUM = re.compile(r'(off|auto|main|0x[0-9A-Fa-f]{1,8}|\d{1,10})(\s*#.*)?', re.I)
_WG_KEEP = {
    'privatekey': _WG_KEY, 'publickey': _WG_KEY, 'presharedkey': _WG_KEY,
    'address': _WG_NETS, 'allowedips': _WG_NETS,
    'endpoint': re.compile(r'[A-Za-z0-9._:\[\]%-]+(\s*#.*)?'),
    'listenport': _WG_NUM, 'mtu': _WG_NUM, 'table': _WG_NUM, 'fwmark': _WG_NUM, 'persistentkeepalive': _WG_NUM,
}


def sanitize_wireguard(text):
    """Returns (clean_config, warnings, summary). Raises ConfigError."""
    text = _clean_text(text)
    out, warnings, dropped = [], [], set()
    section = None
    seen = {'interface': False, 'peer': 0, 'privatekey': False}
    summary = {'address': [], 'endpoint': [], 'allowed_ips': []}
    for raw in text.split('\n'):
        s = raw.strip()
        if s.startswith('[') and s.endswith(']'):
            section = s[1:-1].strip().lower()
            if section == 'interface':
                seen['interface'] = True
            elif section == 'peer':
                seen['peer'] += 1
            out.append(s)
            continue
        if not s or s.startswith('#') or s.startswith(';'):
            out.append(raw)
            continue
        if '=' not in s:
            raise ConfigError(f'This line is not a WireGuard setting: "{s[:60]}"')
        key, val = (p.strip() for p in s.split('=', 1))
        lk = key.lower()
        if lk in _WG_DROP:
            dropped.add(_WG_DROP[lk])
            continue
        if lk not in _WG_KEEP or not _WG_KEEP[lk].fullmatch(val):
            raise ConfigError(f'This line is not a WireGuard setting this page can use: "{s[:60]}"')
        if lk == 'privatekey':
            seen['privatekey'] = True
        elif lk == 'address':
            summary['address'] += [a.strip() for a in val.split(',') if a.strip()]
        elif lk == 'endpoint':
            summary['endpoint'].append(val)
        elif lk == 'allowedips':
            summary['allowed_ips'] += [a.strip() for a in val.split(',') if a.strip()]
        out.append(f'{key} = {val}')
    if not seen['interface'] or not seen['privatekey']:
        raise ConfigError('This is not a complete WireGuard configuration: it needs an [Interface] '
                          'section with a PrivateKey.')
    if not seen['peer']:
        raise ConfigError('This WireGuard configuration has no [Peer] section (the server to connect to).')
    if not summary['endpoint']:
        warnings.append('No Endpoint is set, so this Pi will only connect when the server contacts it first.')
    for d in sorted(dropped):
        warnings.append(f'Removed the {d} line.')
    summary['full_tunnel'] = any(a in ('0.0.0.0/0', '::/0') for a in summary['allowed_ips'])
    return '\n'.join(out).strip() + '\n', warnings, summary


# Only these options are kept from a pasted profile. Everything else is removed, above all
# what runs programs or loads libraries (up, plugin, ...): the VPN manager runs as root.
_OVPN_KEEP = set("""
    client tls-client pull dev dev-type proto proto-force remote remote-random remote-random-hostname
    resolv-retry nobind bind port lport rport local float persist-key persist-tun persist-remote-ip
    persist-local-ip remote-cert-tls remote-cert-eku remote-cert-ku verify-x509-name verify-hash
    peer-fingerprint tls-version-min tls-version-max tls-cipher tls-ciphersuites tls-groups
    tls-cert-profile tls-timeout tls-exit cipher data-ciphers data-ciphers-fallback ncp-ciphers
    ncp-disable auth auth-nocache auth-retry key-direction keysize comp-lzo comp-noadapt compress
    allow-compression ping ping-restart ping-exit ping-timer-rem keepalive inactive
    reneg-sec reneg-bytes reneg-pkts hand-window tran-window connect-retry connect-retry-max
    connect-timeout server-poll-timeout explicit-exit-notify mute mute-replay-warnings verb
    replay-window no-replay tun-mtu tun-mtu-extra tun-mtu-max link-mtu mssfix fragment mtu-disc
    mtu-test sndbuf rcvbuf txqueuelen socket-flags fast-io shaper passtos mark
    route route-ipv6 route-metric route-delay route-method route-nopull route-noexec route-gateway
    route-ipv6-gateway redirect-gateway redirect-private block-ipv6
    dhcp-option dns pull-filter ifconfig ifconfig-ipv6 ifconfig-nowarn topology push-peer-info
    allow-recursive-routing http-proxy http-proxy-option http-proxy-retry socks-proxy socks-proxy-retry
    ignore-unknown-option compat-mode disable-dco setenv setenv-safe
""".split())
# Options whose argument is a file name (unless the content is inline: <ca>...</ca>)
_OVPN_FILE_ARGS = {'ca', 'cert', 'key', 'tls-auth', 'tls-crypt', 'tls-crypt-v2', 'pkcs12', 'secret',
                   'dh', 'crl-verify', 'extra-certs', 'http-proxy-user-pass', 'auth-user-pass'}
_OVPN_BLOCKS = _OVPN_FILE_ARGS | {'peer-fingerprint', 'verify-hash'}
_OVPN_LINE_MAX = 250        # OpenVPN reads longer lines in pieces


def _ovpn_option(s, inline, dropped):
    """Check one option line. Returns (name, args, line to keep or None)."""
    if re.search(r'[\x00-\x08\x0b-\x1f\x7f]', s):
        raise ConfigError('This profile has control characters in it. Paste it again as plain text.')
    parts, prefix = s.split(), ''
    # "setenv opt X ..." and "--X ..." are other ways to write option X
    while len(parts) > 2 and parts[0].lstrip('-').lower() == 'setenv' and parts[1].strip('"\'') == 'opt':
        parts, prefix = parts[2:], 'setenv opt '     # kept: OpenVPN then skips an option it doesn't know
    name = re.sub(r'^--', '', parts[0])
    if not re.fullmatch(r'[A-Za-z0-9-]+', name):
        # quotes or backslashes in an option name only serve to hide it
        raise ConfigError(f'This line is not a normal OpenVPN setting: "{s[:60]}"')
    name, args = name.lower(), parts[1:]
    if name in _OVPN_FILE_ARGS:
        return name, args, None
    ok = name in _OVPN_KEEP
    if name in ('setenv', 'setenv-safe'):           # would reach the environment of helper programs
        ok = bool(args) and re.fullmatch(r'(UV|IV)_[A-Za-z0-9_]+|FORWARD_COMPATIBLE|CLIENT_CERT', args[0]) is not None
    elif name in ('dev', 'dev-type'):
        ok = bool(args) and re.fullmatch(r'(tun|tap)[A-Za-z0-9]{0,12}', args[0]) is not None
    elif name in ('http-proxy', 'socks-proxy') and len(args) > 2:
        # a third argument is a file name, except these words
        ok = all(a in ('auto', 'auto-nct', 'none', 'basic', 'ntlm2') for a in args[2:])
    if not ok:
        dropped.add(name)
        return name, args, None
    return name, args, prefix + ' '.join([name] + args)


def sanitize_openvpn(text):
    """Returns (clean_config, warnings, summary). Raises ConfigError."""
    text = _clean_text(text)
    out, warnings, dropped = [], [], set()
    remotes, proto, needs_auth = [], None, False
    has_client = False
    lines = text.split('\n')
    # inline blocks present anywhere in the file count for the file-argument check
    inline = {m.group(1).lower() for m in (re.match(r'^\s*<([A-Za-z0-9-]+)>\s*$', raw) for raw in lines) if m}
    block, keep_block = None, False
    for raw in lines:
        s = raw.strip()
        if len(raw) > _OVPN_LINE_MAX and not s.startswith(('#', ';')):
            raise ConfigError(f'This line is too long for an OpenVPN profile: "{s[:60]}..."')
        if block:
            # OpenVPN ends a section at any line that starts with its closing tag
            if s.startswith('</'):
                if s != f'</{block}>':
                    raise ConfigError(f'The <{block}> section is not closed correctly: "{s[:60]}"')
                block = None
            if keep_block:
                out.append(s)
            continue
        if not s or s[0] in '#;':
            continue
        if s in ('<connection>', '</connection>'):   # holds normal options
            out.append(s)
            continue
        m = re.match(r'^<([A-Za-z0-9-]+)>$', s)
        if m:
            block = m.group(1)
            keep_block = block in _OVPN_BLOCKS
            if keep_block:
                out.append(s)
            else:
                dropped.add(f'<{block}>')
            continue
        name, args, line = _ovpn_option(s, inline, dropped)
        if name == 'auth-user-pass':
            if 'auth-user-pass' not in inline:
                needs_auth = True
            continue  # the agent adds its own line pointing at the saved user name/password
        if name in _OVPN_FILE_ARGS:
            if name not in inline and args:
                raise ConfigError(f'The profile refers to a separate file ("{name} {args[0]}"). Paste a profile '
                                  f'that has everything inside it - most VPN providers offer this as a single '
                                  f'.ovpn download with <{name}> ... </{name}> sections.')
            # "tls-auth [inline] 1": the direction is a setting of its own
            if name in ('tls-auth', 'secret') and len(args) > 1 and args[1] in ('0', '1'):
                out.append(f'key-direction {args[1]}')
            continue
        if line is None:
            continue
        if name == 'remote' and args:
            remotes.append(' '.join(args[:3]))
        elif name == 'proto' and args:
            proto = args[0]
        elif name in ('client', 'tls-client', 'pull'):
            has_client = True
        out.append(line)
    if block:
        raise ConfigError(f'The <{block}> section is never closed - the profile looks cut off.')
    if not remotes:
        raise ConfigError('This OpenVPN profile has no "remote" line (the server to connect to).')
    if not has_client:
        warnings.append('The profile has no "client" line - it may be a server profile.')
    for d in sorted(dropped):
        warnings.append(f'Removed the "{d}" line (not needed or not allowed here).')
    return '\n'.join(out).strip() + '\n', warnings, {'remotes': remotes, 'proto': proto,
                                                    'needs_auth': needs_auth}


def sanitize_zerotier(text):
    text = _clean_text(text)
    m = re.search(r'(?<![0-9A-Fa-f])([0-9A-Fa-f]{16})(?![0-9A-Fa-f])', text)
    if not m:
        raise ConfigError('Enter the 16-character ZeroTier network ID, e.g. 8056c2e21c000001 '
                          '(shown at the top of the network page in ZeroTier Central).')
    nwid = m.group(1).lower()
    return nwid + '\n', [], {'network_id': nwid}


def _plist_value(el):
    tag = el.tag.lower()
    if tag == 'dict':
        out, kids, i = {}, list(el), 0
        while i < len(kids) - 1:
            if kids[i].tag.lower() == 'key':
                out[(kids[i].text or '').strip()] = _plist_value(kids[i + 1])
                i += 2
            else:
                i += 1
        return out
    if tag == 'array':
        return [_plist_value(c) for c in el]
    if tag == 'true':
        return True
    if tag == 'false':
        return False
    return (el.text or '').strip()


def parse_warp_xml(text):
    """The Cloudflare WARP managed-deployment file (mdm.xml): one <dict>, or an <array> of them."""
    import xml.etree.ElementTree as ET
    if re.search(r'<!ENTITY', text, re.I):
        raise ConfigError('This XML file contains entity definitions, which are not allowed.')
    body = re.sub(r'<\?xml[^>]*\?>|<!DOCTYPE[^>]*>', '', text).strip()
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise ConfigError(f'This is not valid XML ({e}). Paste the whole mdm.xml file.')
    if root.tag.lower() == 'plist' and len(root):
        root = root[0]
    val = _plist_value(root)
    configs = val if isinstance(val, list) else [val]
    configs = [c for c in configs if isinstance(c, dict)]
    if not configs or not any(c.get('organization') for c in configs):
        raise ConfigError('This XML has no "organization" (your Zero Trust team name). Paste the WARP '
                          'mdm.xml file from your Cloudflare Zero Trust administrator.')
    return configs


def sanitize_warp(text):
    text = _clean_text(text)
    configs = parse_warp_xml(text)
    c = next(c for c in configs if c.get('organization'))
    warnings = []
    has_token = bool(c.get('auth_client_id') and c.get('auth_client_secret'))
    if not has_token:
        warnings.append('This file has no service token (auth_client_id / auth_client_secret), so the Pi '
                        'cannot sign in to Cloudflare by itself. Ask your Zero Trust administrator for a '
                        'version with a service token.')
    if len(configs) > 1:
        warnings.append(f'The file has {len(configs)} configurations; the first one '
                        f'("{c.get("display_name") or c.get("organization")}") is used.')
    if str(c.get('auto_connect', '1')).strip() in ('0', 'false', 'False', ''):
        warnings.append('auto_connect is off in this file; the Pi will still connect when you press Connect.')
    summary = {'organization': c.get('organization'), 'display_name': c.get('display_name'),
               'service_mode': c.get('service_mode') or 'warp', 'service_token': has_token}
    return text.strip() + '\n', warnings, summary


SANITIZERS = {'wireguard': sanitize_wireguard, 'openvpn': sanitize_openvpn,
              'zerotier': sanitize_zerotier, 'warp': sanitize_warp}


def summarize(kind):
    """What the saved configuration does, without any keys. None if not configured."""
    text = read_text(FILES[kind])
    if not text:
        return None
    try:
        _, _, summary = SANITIZERS[kind](text)
    except ConfigError:
        return {'invalid': True}
    if kind == 'openvpn':
        summary['credentials_saved'] = os.path.exists(FILES['openvpn_auth'])
    return summary


# ──────────────────────────────────────────────────────────── agent ────────
def _run(cmd, timeout=30, env=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout or '') + (p.stderr or '')
    except FileNotFoundError:
        return 127, f'{cmd[0]} is not installed'
    except subprocess.TimeoutExpired:
        return 124, f'{cmd[0]} took too long'


def iface_addresses(iface):
    if not iface:
        return []
    rc, out = _run(['ip', '-o', 'addr', 'show', 'dev', iface], timeout=5)
    if rc:
        return []
    addrs = []
    for line in out.splitlines():
        p = line.split()
        if len(p) > 3 and p[2] in ('inet', 'inet6') and not p[3].startswith('fe80'):
            addrs.append(p[3])
    return addrs


class Handler:
    kind = ''
    binary = ''

    def __init__(self):
        self.rev = None
        self.state = 'off'
        self.message = ''
        self.iface = None
        self.details = {}
        self.log = collections.deque(maxlen=60)
        self.retry_at = 0
        self.backoff = 5
        self.was_running = False

    # subclasses
    def installed(self):
        # Linux only: never touch VPN software installed on a Windows/Mac computer
        return ON_LINUX and shutil.which(self.binary) is not None

    def running(self):
        raise NotImplementedError

    def start(self):
        raise NotImplementedError

    def stop(self):
        raise NotImplementedError

    def refresh(self):
        pass

    def add_log(self, line):
        line = line.rstrip()
        if line:
            self.log.append(time.strftime('%H:%M:%S ') + line[:400])

    def set(self, state, message=''):
        self.state, self.message = state, message

    def reconcile(self, want, configured):
        if not self.installed():
            self.set('unavailable', f'{self.binary} is not installed in this build.')
            return
        if not configured or not want['enabled']:
            if self.running():
                self.add_log('Disconnecting')
                self.stop()
            self.rev = None
            self.iface = None
            self.details = {}
            self.backoff = 5
            self.set('off', 'Not set up.' if not configured else 'Turned off.')
            return
        now = time.time()
        if want['rev'] != self.rev:
            if self.running():
                self.stop()
            self.rev = want['rev']
            self.backoff, self.retry_at = 5, 0
            self._start_safely()
        elif not self.running():
            if self.was_running:
                self.was_running = False
                self.retry_at = now + self.backoff
                self.add_log(f'Stopped unexpectedly - trying again in {self.backoff} s')
                self.backoff = min(self.backoff * 2, 60)
            if now >= self.retry_at:
                self._start_safely()
            elif self.state != 'error':
                self.set('connecting', f'Trying again in {int(self.retry_at - now) + 1} s.')
        if self.running():
            self.was_running = True
            try:
                self.refresh()
            except Exception as e:  # never let one VPN stop the agent
                self.add_log(f'Status check failed: {e}')

    def _start_safely(self):
        self.set('connecting', 'Starting…')
        try:
            self.start()
        except ConfigError as e:
            self.set('error', str(e))
            self.retry_at = time.time() + 3600
        except Exception as e:
            self.set('error', f'Could not start: {e}')
            self.add_log(f'Could not start: {e}')
            self.retry_at = time.time() + self.backoff
            self.backoff = min(self.backoff * 2, 60)

    def status(self):
        return {'state': self.state, 'message': self.message, 'interface': self.iface,
                'addresses': iface_addresses(self.iface) if self.state in ('connected', 'connecting', 'waiting') else [],
                'details': self.details, 'log': list(self.log)[-40:]}


class ProcHandler(Handler):
    """A VPN client that runs as a long-lived process."""

    def __init__(self):
        super().__init__()
        self.proc = None

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def spawn(self, cmd, env=None):
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     bufsize=1, env=env, start_new_session=True)
        proc = self.proc
        threading.Thread(target=self._reader, args=(proc,), daemon=True).start()

    def _reader(self, proc):
        for line in proc.stdout:
            self.add_log(line)
            try:
                self.on_line(line)
            except Exception:
                pass
        code = proc.wait()
        self.add_log(f'{self.binary} exited (code {code})')

    def on_line(self, line):
        pass

    def stop(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(5)
        self.was_running = False


class WireGuard(Handler):
    kind, binary = 'wireguard', 'wg-quick'

    @property
    def conf(self):
        return os.path.join(RUN_DIR, WG_IFACE + '.conf')

    def running(self):
        return _run(['ip', 'link', 'show', 'dev', WG_IFACE], timeout=5)[0] == 0

    def start(self):
        clean, _, _ = sanitize_wireguard(read_text(FILES['wireguard']) or '')
        write_private(self.conf, clean)
        if self.running():
            self.stop()
        self.add_log('Bringing up WireGuard')
        rc, out = _run(['wg-quick', 'up', self.conf], timeout=60)
        for line in out.splitlines():
            self.add_log(line)
        if rc:
            hint = out.strip().splitlines()[-1] if out.strip() else f'exit code {rc}'
            if 'Operation not supported' in out or 'Unknown device type' in out:
                hint = "this system's Linux kernel has no WireGuard support"
            _run(['ip', 'link', 'del', 'dev', WG_IFACE], timeout=10)
            raise RuntimeError(hint)
        self.iface = WG_IFACE

    def stop(self):
        if os.path.exists(self.conf):
            rc, out = _run(['wg-quick', 'down', self.conf], timeout=30)
            if rc == 0:
                self.was_running = False
                return
        _run(['ip', 'link', 'del', 'dev', WG_IFACE], timeout=10)
        self.was_running = False

    def refresh(self):
        self.iface = WG_IFACE
        rc, out = _run(['wg', 'show', WG_IFACE, 'latest-handshakes'], timeout=5)
        latest = 0
        for line in out.splitlines():
            p = line.split()
            if len(p) == 2 and p[1].isdigit():
                latest = max(latest, int(p[1]))
        rc2, tr = _run(['wg', 'show', WG_IFACE, 'transfer'], timeout=5)
        rx = tx = 0
        for line in tr.splitlines():
            p = line.split()
            if len(p) == 3 and p[1].isdigit() and p[2].isdigit():
                rx += int(p[1]); tx += int(p[2])
        self.details = {'received_bytes': rx, 'sent_bytes': tx}
        if latest and time.time() - latest < 180:
            self.details['last_handshake_s'] = int(time.time() - latest)
            self.set('connected', 'Connected.')
        else:
            self.set('connecting', 'Waiting for the server to answer. If this lasts, check the server '
                                   'address/port and that this Pi\'s public key is added on the server.')


class OpenVPN(ProcHandler):
    kind, binary = 'openvpn', 'openvpn'

    def start(self):
        clean, _, summary = sanitize_openvpn(read_text(FILES['openvpn']) or '')
        if summary['needs_auth']:
            if not os.path.exists(FILES['openvpn_auth']):
                raise ConfigError('This profile needs a user name and password. Enter them and save again.')
            clean += f'auth-user-pass {FILES["openvpn_auth"]}\n'
        conf = os.path.join(RUN_DIR, 'openvpn.ovpn')
        write_private(conf, clean)
        self.iface = None
        self.add_log('Starting OpenVPN')
        self.spawn(['openvpn', '--config', conf, '--script-security', '1', '--verb', '3', '--auth-nocache',
                    '--auth-retry', 'none'])

    def on_line(self, line):
        m = re.search(r'TUN/TAP device (\S+) opened', line)
        if m:
            self.iface = m.group(1)
        if 'Initialization Sequence Completed' in line:
            self.backoff = 5
            self.set('connected', 'Connected.')
        elif 'AUTH_FAILED' in line:
            self.set('error', 'The server refused the user name or password.')
            self.retry_at = time.time() + 300
        elif 'Cannot resolve host' in line or 'RESOLVE:' in line:
            self.set('connecting', "Can't find the server's address - check this Pi's internet/DNS.")
        elif 'TLS Error' in line or 'TLS handshake failed' in line:
            self.set('connecting', 'The server is not answering (TLS handshake failed). Retrying…')
        elif 'Restart pause' in line or 'SIGUSR1' in line:
            if self.state == 'connected':
                self.set('connecting', 'Connection lost - reconnecting…')
        elif 'Options error' in line:
            self.set('error', line.split('Options error:', 1)[-1].strip()[:200])

    def reconcile(self, want, configured):
        # keep an AUTH_FAILED error visible instead of hammering the server
        if self.state == 'error' and not self.running() and want['rev'] == self.rev and want['enabled'] \
                and time.time() < self.retry_at:
            return
        super().reconcile(want, configured)


class ZeroTier(ProcHandler):
    kind, binary = 'zerotier', 'zerotier-one'

    def __init__(self):
        super().__init__()
        self.nwid = None

    def cli(self, *args):
        return _run(['zerotier-cli', f'-D{ZT_HOME}', *args], timeout=10)

    def start(self):
        nwid, _, _ = sanitize_zerotier(read_text(FILES['zerotier']) or '')
        self.nwid = nwid.strip()
        os.makedirs(ZT_HOME, exist_ok=True)
        os.chmod(ZT_HOME, 0o700)
        self.details = {'network_id': self.nwid}
        self.add_log('Starting ZeroTier')
        self.spawn(['zerotier-one', '-U', ZT_HOME])

    def refresh(self):
        rc, out = self.cli('-j', 'info')
        if rc:
            self.set('connecting', 'Starting ZeroTier…')
            return
        try:
            info = json.loads(out)
            self.details['node_id'] = info.get('address')
            self.details['online'] = info.get('online')
        except ValueError:
            pass
        rc, out = self.cli('-j', 'listnetworks')
        nets = []
        if rc == 0:
            try:
                nets = json.loads(out) or []
            except ValueError:
                nets = []
        mine = None
        for n in nets:
            nid = str(n.get('nwid') or n.get('id') or '').lower()
            if nid == self.nwid:
                mine = n
            elif nid:
                self.add_log(f'Leaving old network {nid}')
                self.cli('leave', nid)
        if mine is None:
            self.add_log(f'Joining network {self.nwid}')
            self.cli('join', self.nwid)
            self.set('connecting', 'Joining the network…')
            return
        self.iface = mine.get('portDeviceName') or None
        st = str(mine.get('status') or '')
        node = self.details.get('node_id') or '?'
        if st == 'OK':
            self.details['network_name'] = mine.get('name')
            self.set('connected', f'Connected to {mine.get("name") or self.nwid}.')
        elif st == 'ACCESS_DENIED':
            self.set('waiting', f'Waiting for approval: in ZeroTier Central, open this network, find member '
                                f'{node} and tick "Auth".')
        elif st == 'NOT_FOUND':
            self.set('error', 'ZeroTier says this network does not exist - check the network ID.')
        elif st == 'PORT_ERROR':
            self.set('error', 'ZeroTier could not create its network adapter.')
        else:
            self.set('connecting', 'Getting the network settings…' if not self.details.get('online')
                     else 'Waiting for the network to answer…')


class Warp(ProcHandler):
    """Cloudflare WARP / Zero Trust client, enrolled from the pasted mdm.xml."""
    kind, binary = 'warp', 'warp-svc'

    def __init__(self):
        super().__init__()
        self.last_connect = 0
        self.last_reg = 0

    def installed(self):
        return ON_LINUX and shutil.which('warp-svc') is not None and shutil.which('warp-cli') is not None

    def cli(self, *args, timeout=15):
        return _run(['warp-cli', '--accept-tos', *args], timeout=timeout)

    @property
    def mdm(self):
        return os.path.join(WARP_DIR, 'mdm.xml')

    def start(self):
        xml, _, summary = sanitize_warp(read_text(FILES['warp']) or '')
        os.makedirs(WARP_DIR, exist_ok=True)
        old = read_text(self.mdm)
        if old is not None and old != xml:
            # a different organization/token: forget the old enrollment
            for name in os.listdir(WARP_DIR):
                if name.startswith('reg') or name.startswith('conf'):
                    try:
                        os.remove(os.path.join(WARP_DIR, name))
                    except OSError:
                        pass
        write_private(self.mdm, xml)
        self.details = {'organization': summary['organization']}
        self.iface = 'CloudflareWARP'
        self.last_connect = self.last_reg = 0
        self.start_dbus()
        self.add_log('Starting Cloudflare WARP')
        self.spawn(['warp-svc', '--accept-tos'])

    def start_dbus(self):
        """warp-svc talks to the system message bus; a container has none running by default."""
        if not shutil.which('dbus-daemon') or os.path.exists('/run/dbus/system_bus_socket'):
            return
        os.makedirs('/run/dbus', exist_ok=True)
        try:
            os.remove('/run/dbus/pid')
        except OSError:
            pass
        rc, out = _run(['dbus-daemon', '--system', '--fork'], timeout=10)
        if rc:
            self.add_log(f'Could not start the message bus: {out.strip()[:200]}')

    def stop(self):
        if self.running():
            self.cli('disconnect', timeout=10)
        super().stop()

    def refresh(self):
        rc, out = self.cli('status', timeout=10)
        if rc:
            self.set('connecting', 'Starting the WARP service…')
            return
        m = re.search(r'Status update:\s*([A-Za-z]+)', out)
        status = m.group(1).lower() if m else ''
        r = re.search(r'Reason:\s*(.+)', out)
        reason = r.group(1).strip() if r else ''
        now = time.time()
        if now - self.last_reg > 30:
            self.last_reg = now
            rc2, reg = self.cli('registration', 'show', timeout=10)
            if rc2 == 0:
                d = re.search(r'Device ID:\s*(\S+)', reg)
                o = re.search(r'Organization:\s*(.+)', reg)
                if d:
                    self.details['device_id'] = d.group(1)
                if o:
                    self.details['organization'] = o.group(1).strip()
        if status == 'connected':
            self.backoff = 5
            self.set('connected', 'Connected to Cloudflare Zero Trust.')
        elif 'registration missing' in reason.lower():
            self.set('connecting' if now - self.started_at() < 60 else 'error',
                     'Signing in to Cloudflare… If this lasts, the file needs a valid service token '
                     '(auth_client_id / auth_client_secret).')
        elif status in ('disconnected', 'unable', ''):
            if now - self.last_connect > 30:
                self.last_connect = now
                self.add_log('Asking WARP to connect')
                self.cli('connect', timeout=15)
            self.set('connecting', f'Connecting… {reason}'.strip())
        else:
            self.set('connecting', f'{status.capitalize()}… {reason}'.strip())

    def started_at(self):
        return getattr(self, '_started', 0)

    def spawn(self, cmd, env=None):
        self._started = time.time()
        super().spawn(cmd, env)

    def reconcile(self, want, configured):
        super().reconcile(want, configured)
        if self.state == 'unavailable' and ON_LINUX:
            self.message = ('Cloudflare WARP is not installed. Cloudflare only makes it for 64-bit systems, '
                            'so use 64-bit Raspberry Pi OS.')
        if not configured and os.path.exists(self.mdm) and self.installed():
            try:
                os.remove(self.mdm)   # forget the organization once the user removes it
            except OSError:
                pass


class Agent:
    def __init__(self):
        self.handlers = {'wireguard': WireGuard(), 'openvpn': OpenVPN(), 'zerotier': ZeroTier(),
                         'warp': Warp()}
        self.started = time.time()
        self.stopping = False

    def configured(self, kind):
        return bool((read_text(FILES[kind]) or '').strip())

    def tick(self):
        state = load_state()
        for kind, h in self.handlers.items():
            try:
                h.reconcile(state[kind], self.configured(kind))
            except Exception as e:
                h.set('error', f'Unexpected problem: {e}')
                h.add_log(f'Unexpected problem: {e}')
        self.write_status()

    def write_status(self):
        write_json(STATUS_FILE, {
            'agent': {'pid': os.getpid(), 'started': self.started, 'heartbeat': time.time()},
            'kinds': {k: dict(h.status(), installed=h.installed()) for k, h in self.handlers.items()},
        })

    def shutdown(self, *_):
        self.stopping = True

    def run(self):
        ensure_dir()
        os.makedirs(RUN_DIR, exist_ok=True)
        signal.signal(signal.SIGTERM, self.shutdown)
        signal.signal(signal.SIGINT, self.shutdown)
        print('TAK Video Restreamer VPN manager started', flush=True)
        while not self.stopping:
            self.tick()
            for _ in range(20):
                if self.stopping:
                    break
                time.sleep(0.1)
        print('Stopping VPNs…', flush=True)
        for h in self.handlers.values():
            try:
                if h.installed() and h.running():
                    h.stop()
            except Exception:
                pass
        try:
            os.remove(STATUS_FILE)
        except OSError:
            pass


if __name__ == '__main__':
    if sys.platform.startswith('win'):
        sys.exit('The VPN manager only runs on Linux.')
    Agent().run()
