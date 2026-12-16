"""
CoT relay: listen for Cursor-on-Target messages on port 8087 (TCP and UDP, the
standard TAK "input" port) and forward every message to the upstream server
over one TCP connection.

  ATAK / WinTAK / drones / gateways --CoT--> this restreamer :8087 --TCP--> upstream :8087

Messages are the usual CoT XML events (<event ...>...</event>, with or without
an <?xml ...?> line in front). Each one is passed on unchanged. TAK protocol
(protobuf) messages are not converted; they are counted as "not CoT XML" and
dropped - TAK clients sending to a plain :8087 input use XML.

The upstream connection is plain TCP, or TLS with a client certificate (see
cot_tls.py). With TLS, TAK Server puts everything sent here into the groups of
that certificate's user. If TLS is chosen but cannot be set up, nothing is sent:
it never falls back to plain TCP.

Settings: see _cot_cfg() in app/api/outputs.py (DATA_DIR/cot.json).
Environment:
  COT_LISTEN_PORT  port to listen on here (default 8087)
  COT_LISTEN=0     don't listen at all
"""
import collections
import html
import ipaddress
import logging
import os
import re
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

LISTEN_PORT = int(os.environ.get('COT_LISTEN_PORT', '8087'))
LISTEN_ON = os.environ.get('COT_LISTEN', '1').lower() not in ('0', 'false', 'no', 'off')

MAX_MESSAGE = 1024 * 1024        # one CoT event larger than this is junk
QUEUE_MAX = 5000                 # messages waiting for the upstream (oldest dropped first)
MAX_CLIENTS = 200
HISTORY_MAX = 1000               # messages kept (in memory only) for the CoT page
HISTORY_BYTES = 16 * 1024 * 1024
PING_EVERY = 30                  # TLS link: seconds between TAK pings

_EVENT_START = re.compile(rb'<event[\s>/]')
_ATTR = {name: re.compile(rb'\b' + name.encode() + rb'\s*=\s*["\']([^"\']{0,200})["\']')
         for name in ('uid', 'type', 'callsign', 'how')}


_POINT = re.compile(rb'<point\b([^>]*)>')
_POINT_ATTR = {name: re.compile(rb'\b' + name.encode() + rb'\s*=\s*["\']\s*([-+0-9.eE]+)\s*["\']')
               for name in ('lat', 'lon')}


def _attr(msg, name):
    m = _ATTR[name].search(msg)
    return html.unescape(m.group(1).decode('utf-8', 'replace')) if m else None


def _position(msg):
    """[lat, lon], or None. 0,0 is what TAK devices send when they have no GPS fix."""
    p = _POINT.search(msg)
    if not p:
        return None
    try:
        lat, lon = (float(_POINT_ATTR[k].search(p.group(1)).group(1)) for k in ('lat', 'lon'))
    except (AttributeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return [lat, lon]


def _ping():
    now = datetime.now(timezone.utc)
    t = now.strftime('%Y-%m-%dT%H:%M:%SZ')
    stale = (now + timedelta(seconds=PING_EVERY)).strftime('%Y-%m-%dT%H:%M:%SZ')
    return (f'<event version="2.0" uid="tak-video-restreamer-ping" type="t-x-c-t" how="m-g" time="{t}" start="{t}" '
            f'stale="{stale}"><point lat="0" lon="0" hae="0" ce="9999999" le="9999999"/><detail/></event>').encode()


class CotParser:
    """Splits a byte stream into complete <event> ... </event> messages."""

    def __init__(self):
        self.buf = b''
        self.junk = 0      # bytes thrown away (not CoT XML)

    def feed(self, data):
        self.buf += data
        out = []
        while True:
            m = _EVENT_START.search(self.buf)
            if not m:
                # keep a short tail in case "<event" is split across reads
                keep = 16
                if len(self.buf) > keep:
                    self.junk += len(self.buf) - keep
                    self.buf = self.buf[-keep:]
                break
            start = m.start()
            if start:
                prefix = self.buf[:start]
                # an <?xml ...?> line before the event is normal, not junk
                if not prefix.strip().startswith(b'<?xml'):
                    self.junk += len(prefix.strip())
                self.buf = self.buf[start:]
            gt = self.buf.find(b'>')
            if gt == -1:
                if len(self.buf) > MAX_MESSAGE:
                    self.junk += len(self.buf)
                    self.buf = b''
                break
            if self.buf[gt - 1:gt] == b'/':          # <event ... />
                end = gt + 1
            else:
                close = self.buf.find(b'</event>', gt)
                if close == -1:
                    if len(self.buf) > MAX_MESSAGE:
                        self.junk += len(self.buf)
                        self.buf = b''
                    break
                end = close + len(b'</event>')
            out.append(self.buf[:end])
            self.buf = self.buf[end:]
        return out


def split_host(server):
    """'10.1.2.3:554' -> '10.1.2.3';  '[fd00::1]:554' -> 'fd00::1'."""
    s = (server or '').strip()
    if s.startswith('['):
        return s[1:s.find(']')] if ']' in s else s.strip('[]')
    if s.count(':') == 1:
        return s.split(':', 1)[0]
    return s


def _is_loopback(host):
    if host.lower() in ('localhost', '0.0.0.0', '::'):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_allowed(entries):
    """Address ranges [(first, last)] from '10.1.2.3', '10.1.2.0/24' or '10.1.2.10-10.1.2.20'.
    Raises ValueError naming the entry that cannot be used."""
    out = []
    for entry in entries:
        try:
            if '-' in entry:
                lo, hi = (ipaddress.IPv4Address(x.strip()) for x in entry.split('-'))
                if lo > hi:
                    raise ValueError
            else:
                net = ipaddress.IPv4Network(entry.strip(), strict=False)
                lo, hi = net[0], net[-1]
        except ValueError:
            raise ValueError(entry) from None
        out.append((int(lo), int(hi)))
    return out


class CotRelay:
    def __init__(self, target_fn, listen_port=LISTEN_PORT):
        self.allowed = None                   # None: everybody; else ranges from parse_allowed
        self.refused = {}                     # ip -> {'last', 'count'}: senders not on the list
        self.target_fn = target_fn            # () -> (host, port), (host, port, 'tls', cert revision, check name) or None
        self.listen_port = listen_port
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.queue = collections.deque()
        self.clients = {}                     # id -> {'addr', 'since', 'messages'}
        self.udp_senders = {}                 # ip -> {'last', 'messages'}
        self.recent = collections.deque(maxlen=15)
        self.history = collections.deque()    # (info, raw message), oldest first
        self.history_bytes = 0
        # ids keep growing across restarts, so an open CoT page carries on
        self._msg_id = int(time.time() * 1000)
        self.stats = {'received': 0, 'forwarded': 0, 'dropped': 0, 'not_cot_bytes': 0}
        self.listen_state = {'tcp': 'off', 'udp': 'off', 'error': None}
        self.up = {'state': 'off', 'target': None, 'message': 'No upstream server set.', 'since': time.time()}
        self.started = False
        self._next_id = 0

    # ------------------------------------------------------------ public ---
    def start(self):
        if self.started:
            return
        self.started = True
        if LISTEN_ON:
            threading.Thread(target=self._tcp_listen, name='cot-tcp', daemon=True).start()
            threading.Thread(target=self._udp_listen, name='cot-udp', daemon=True).start()
        threading.Thread(target=self._sender, name='cot-upstream', daemon=True).start()
        logger.info('CoT relay started (listening on %s)', self.listen_port if LISTEN_ON else 'nothing')

    def status(self):
        with self.lock:
            now = time.time()
            return {
                'listening': LISTEN_ON,
                'listen_port': self.listen_port,
                'tcp': self.listen_state['tcp'],
                'udp': self.listen_state['udp'],
                'listen_error': self.listen_state['error'],
                'tcp_clients': [{'address': c['addr'], 'connected_s': int(now - c['since']),
                                 'messages': c['messages']} for c in self.clients.values()],
                'udp_senders': [{'address': ip, 'last_s': int(now - s['last']), 'messages': s['messages']}
                                for ip, s in self.udp_senders.items() if now - s['last'] < 300],
                'upstream': dict(self.up, since_s=int(now - self.up['since'])),
                'queued': len(self.queue),
                'limited': self.allowed is not None,
                'refused': [{'address': ip, 'count': r['count'], 'last_s': int(now - r['last'])} for ip, r in
                            sorted(self.refused.items(), key=lambda x: -x[1]['last'])],
                **self.stats,
                'recent': list(self.recent)[::-1],
            }

    def set_allowed(self, ranges):
        """Only accept CoT from these ranges (None: from everybody)."""
        with self.lock:
            self.allowed = ranges
            self.refused.clear()

    def _may_send(self, ip):
        with self.lock:
            if self.allowed is None:
                return True
            n = int(ipaddress.IPv4Address(ip))
            if any(lo <= n <= hi for lo, hi in self.allowed):
                return True
            r = self.refused.setdefault(ip, {'last': 0, 'count': 0})
            r['last'] = time.time()
            r['count'] += 1
            if len(self.refused) > 50:        # forget the oldest
                self.refused.pop(min(self.refused, key=lambda k: self.refused[k]['last']))
            return False

    def nudge(self):
        """Settings changed: let the sender re-check the target now."""
        with self.cond:
            self.cond.notify_all()

    def messages(self, after=None, limit=300):
        """Newest messages first, without their XML."""
        with self.lock:
            out = []
            for info, _ in reversed(self.history):
                if (after is not None and info['id'] <= after) or len(out) >= limit:
                    break
                out.append(info)
            return {'messages': out, 'latest': self._msg_id, 'kept': len(self.history)}

    def message(self, mid):
        with self.lock:
            for info, raw in reversed(self.history):
                if info['id'] == mid:
                    return dict(info, xml=raw.decode('utf-8', 'replace'))
        return None

    # ------------------------------------------------------------ intake ---
    def _accept(self, msgs, source):
        if not msgs:
            return
        with self.cond:
            now = time.time()
            for m in msgs:
                self.stats['received'] += 1
                if len(self.queue) >= QUEUE_MAX:
                    self.queue.popleft()
                    self.stats['dropped'] += 1
                self.queue.append(m)
                self._msg_id += 1
                info = {'id': self._msg_id, 'time': now, 'from': source, 'uid': _attr(m, 'uid'),
                        'type': _attr(m, 'type'), 'callsign': _attr(m, 'callsign'),
                        'position': _position(m), 'bytes': len(m)}
                self.recent.append(info)
                self.history.append((info, m))
                self.history_bytes += len(m)
                while len(self.history) > HISTORY_MAX or self.history_bytes > HISTORY_BYTES:
                    self.history_bytes -= len(self.history.popleft()[1])
            self.cond.notify_all()

    def _bind(self, kind):
        fam = socket.AF_INET
        sock = socket.socket(fam, socket.SOCK_STREAM if kind == 'tcp' else socket.SOCK_DGRAM)
        if os.name != 'nt':
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        elif hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):  # don't share the port with another program on Windows
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(('0.0.0.0', self.listen_port))
        return sock

    def _listen_failed(self, kind, e):
        with self.lock:
            self.listen_state[kind] = 'error'
            self.listen_state['error'] = (f'Port {self.listen_port} ({kind.upper()}) is already in use by another '
                                          f'program' if isinstance(e, OSError) and e.errno in (98, 10048, 48)
                                          else f'Could not listen on port {self.listen_port} ({kind.upper()}): {e}')
        logger.warning('CoT relay: %s', self.listen_state['error'])

    def _tcp_listen(self):
        while True:
            try:
                srv = self._bind('tcp')
                srv.listen(32)
                with self.lock:
                    self.listen_state['tcp'] = 'ok'
                    if self.listen_state['udp'] != 'error':
                        self.listen_state['error'] = None
                while True:
                    conn, addr = srv.accept()
                    if not self._may_send(addr[0]):
                        conn.close()
                        continue
                    with self.lock:
                        too_many = len(self.clients) >= MAX_CLIENTS
                    if too_many:
                        conn.close()
                        continue
                    threading.Thread(target=self._tcp_client, args=(conn, addr), daemon=True,
                                     name=f'cot-client-{addr[0]}').start()
            except Exception as e:
                self._listen_failed('tcp', e)
                time.sleep(30)

    def _tcp_client(self, conn, addr):
        with self.lock:
            self._next_id += 1
            cid = self._next_id
            self.clients[cid] = {'addr': f'{addr[0]}:{addr[1]}', 'since': time.time(), 'messages': 0}
        parser = CotParser()
        try:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            while True:
                data = conn.recv(65536)
                if not data or not self._may_send(addr[0]):     # the list can change meanwhile
                    break
                msgs = parser.feed(data)
                with self.lock:
                    self.clients[cid]['messages'] += len(msgs)
                    self.stats['not_cot_bytes'] += parser.junk
                parser.junk = 0
                self._accept(msgs, addr[0])
        except OSError:
            pass
        finally:
            conn.close()
            with self.lock:
                self.clients.pop(cid, None)

    def _udp_listen(self):
        while True:
            try:
                sock = self._bind('udp')
                with self.lock:
                    self.listen_state['udp'] = 'ok'
                    if self.listen_state['tcp'] != 'error':
                        self.listen_state['error'] = None
                while True:
                    data, addr = sock.recvfrom(65535)
                    if not self._may_send(addr[0]):
                        continue
                    parser = CotParser()
                    msgs = parser.feed(data)
                    with self.lock:
                        s = self.udp_senders.setdefault(addr[0], {'last': 0, 'messages': 0})
                        s['last'] = time.time()
                        s['messages'] += len(msgs)
                        self.stats['not_cot_bytes'] += parser.junk + len(parser.buf)
                        if len(self.udp_senders) > 500:   # forget the oldest
                            oldest = min(self.udp_senders, key=lambda k: self.udp_senders[k]['last'])
                            self.udp_senders.pop(oldest, None)
                    self._accept(msgs, addr[0])
            except Exception as e:
                if os.name == 'nt' and isinstance(e, ConnectionResetError):
                    continue   # Windows reports ICMP "port unreachable" from earlier sends here
                self._listen_failed('udp', e)
                time.sleep(30)

    # ------------------------------------------------------------ upstream ---
    def _set_up(self, state, message, target=None):
        if self.up['state'] != state or self.up['message'] != message:
            self.up = {'state': state, 'message': message, 'target': target, 'since': time.time()}
        else:
            self.up['target'] = target

    def _open(self, target):
        """Connect to the upstream. Returns (socket, text for the status line)."""
        host, port = target[0], target[1]
        if len(target) < 3:
            sock = socket.create_connection((host, port), timeout=8)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            return sock, f'Connected to {host}:{port}.'
        from app.services import cot_tls
        ctx = cot_tls.make_context(len(target) > 4 and target[4])   # raises CertError: never sent unencrypted instead
        raw = socket.create_connection((host, port), timeout=8)
        sock = raw
        try:
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock = ctx.wrap_socket(raw, server_hostname=host)
            # With TLS 1.3 a server refuses our certificate only after the handshake has
            # finished on this side: give it a moment before sending anything.
            sock.settimeout(1.5)
            try:
                if not sock.recv(65536):
                    raise ConnectionResetError('the server closed the connection - it may not accept this client certificate')
            except TimeoutError:
                pass                          # quiet: accepted
            who = (cot_tls.describe()['client'] or {}).get('name')
            return sock, f'Connected to {host}:{port} (secure, as {who}).'
        except BaseException:
            sock.close()
            raise

    @staticmethod
    def _drain(sock):
        """Throw away what the server sends us; raises if it closed the connection."""
        sock.setblocking(False)
        try:
            while True:
                if not sock.recv(65536):
                    raise ConnectionResetError('closed by the upstream server')
        except (BlockingIOError, InterruptedError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
            pass
        finally:
            try:
                sock.settimeout(10)
            except OSError:
                pass

    def _sender(self):
        from app.services.cot_tls import CertError, explain
        sock, cur, backoff, last_ping = None, None, 2, 0
        while True:
            problem = None
            try:
                target = self.target_fn()
            except Exception:
                logger.exception('CoT relay: could not read the upstream settings')
                target = None
            if target and _is_loopback(target[0]) and int(target[1]) == self.listen_port:
                problem, target = 'The upstream server points back at this restreamer.', None
            if target != cur:
                backoff = 2
                if sock:
                    sock.close()
                    sock = None
            cur = target
            if not target:
                with self.cond:
                    if problem:
                        self._set_up('error', problem)
                    else:
                        self._set_up('off', 'CoT forwarding is off or no upstream server is set.')
                    if self.queue:
                        self.stats['dropped'] += len(self.queue)
                        self.queue.clear()
                    self.cond.wait(2)
                continue
            label = f'{target[0]}:{target[1]}'
            secure = len(target) > 2
            if sock is None:
                with self.lock:
                    if self.up['state'] != 'error' or self.up['target'] != label:   # keep showing why it failed
                        self._set_up('connecting', f'Connecting to {label}…', label)
                try:
                    sock, text = self._open(target)
                    sock.settimeout(10)
                    backoff, last_ping = 2, time.time()
                    with self.lock:
                        self._set_up('connected', text, label)
                    logger.info('CoT relay: %s', text)
                except (OSError, ValueError, CertError) as e:
                    sock = None
                    if isinstance(e, CertError):
                        msg = str(e)
                    else:
                        why = explain(e) if secure else (getattr(e, 'strerror', None) or e)
                        msg = f"Can't connect to {label}: {why}. Retrying…"
                    with self.cond:
                        self._set_up('error', msg, label)
                        # new CoT also wakes this wait; only a settings change may cut it short
                        until = time.time() + backoff
                        while time.time() < until and self._same_target(cur):
                            self.cond.wait(min(1, max(0.05, until - time.time())))
                    backoff = min(backoff * 2, 30)
                    continue
            with self.cond:
                if not self.queue:
                    self.cond.wait(1)
                if self.queue and not self._same_target(cur):
                    continue          # settings just changed: don't send this to the old server
                batch = list(self.queue)
                self.queue.clear()
            try:
                if batch:
                    self._drain(sock)     # already closed by the server? then keep these for the next connection
                    sock.sendall(b''.join(batch))
                    with self.lock:
                        self.stats['forwarded'] += len(batch)
                    batch = []        # sent: nothing to put back if the check below fails
                if secure and time.time() - last_ping > PING_EVERY:
                    sock.sendall(_ping())
                    last_ping = time.time()
                # notice a connection closed by the server, and discard anything it sends us
                self._drain(sock)
            except OSError as e:
                with self.cond:
                    # put the unsent messages back at the front
                    for m in reversed(batch):
                        if len(self.queue) < QUEUE_MAX:
                            self.queue.appendleft(m)
                    self._set_up('error', f'Lost the connection to {label}: {explain(e) if secure else e}. Reconnecting…', label)
                logger.info('CoT relay lost %s: %s', label, e)
                try:
                    sock.close()
                except OSError:
                    pass
                sock = None
                time.sleep(1)

    def _same_target(self, cur):
        try:
            return self.target_fn() == cur
        except Exception:
            return True

relay = None


def start_relay(target_fn):
    global relay
    if relay is None:
        relay = CotRelay(target_fn)
        relay.start()
    return relay
