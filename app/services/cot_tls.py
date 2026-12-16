"""
Certificates for the secure (TLS) CoT connection to an upstream TAK Server.

TAK Server decides which groups CoT belongs to from the client certificate the
sender connects with, so two things are needed:

  ca      the CA / truststore that signed the server's certificate
  client  this restreamer's own client certificate and its private key

Both can be uploaded as .p12/.pfx (what TAK Server makes) or PEM. They are
converted to PEM with the openssl program and kept in DATA_DIR/cot_tls, readable
only by this program. Passwords are used once for the conversion and not stored;
the private key is never sent back out by the web API.
"""
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import threading

from app.config import DATA_DIR

logger = logging.getLogger(__name__)

DIR = os.path.join(DATA_DIR, 'cot_tls')
CA_FILE = os.path.join(DIR, 'ca.pem')
CERT_FILE = os.path.join(DIR, 'client.pem')
KEY_FILE = os.path.join(DIR, 'client.key')
INFO_FILE = os.path.join(DIR, 'info.json')
MAX_FILE = 1024 * 1024

_CERT_RE = re.compile(rb'-----BEGIN (?:TRUSTED |X509 )?CERTIFICATE-----.+?-----END (?:TRUSTED |X509 )?CERTIFICATE-----', re.S)
_KEY_RE = re.compile(rb'-----BEGIN ((?:RSA |EC |ENCRYPTED )?PRIVATE KEY)-----.+?-----END \1-----', re.S)
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_lock = threading.RLock()


class CertError(Exception):
    """Message is shown to the user."""


def _openssl():
    bundled = os.path.join(_ROOT, 'openssl-local', 'bin', 'openssl.exe')
    if os.name == 'nt' and os.path.exists(bundled):
        return bundled
    exe = shutil.which('openssl')
    if not exe:
        raise CertError('The openssl program was not found on this restreamer, so certificates cannot be read.')
    return exe


def _run(args, password=''):
    """Run openssl. The password goes through the environment, never the command line."""
    exe = _openssl()
    env = dict(os.environ, COT_CERT_PASS=password)
    modules = os.path.join(os.path.dirname(os.path.dirname(exe)), 'lib', 'ossl-modules')
    if os.name == 'nt' and os.path.isdir(modules):
        env['OPENSSL_MODULES'] = modules
        env['OPENSSL_CONF'] = os.path.join(os.path.dirname(os.path.dirname(exe)), 'ssl', 'openssl.cnf')
    try:
        r = subprocess.run([exe] + args, capture_output=True, timeout=30, env=env,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise CertError('Reading the certificate file took too long.')
    return r.returncode, r.stdout, r.stderr.decode('utf-8', 'replace')


def _p12(path, password, *what):
    """openssl pkcs12 on a file; older TAK .p12 files need the legacy ciphers."""
    errors = ''
    for extra in ([], ['-legacy']):
        rc, out, err = _run(['pkcs12', '-in', path, '-passin', 'env:COT_CERT_PASS', *what, *extra], password)
        if rc == 0:
            return out
        errors += err
    low = errors.lower()
    if 'mac verify' in low or 'invalid password' in low:
        raise CertError('The password for this certificate file is not correct.' if password
                        else 'This certificate file needs its password.')
    logger.warning('openssl could not read a .p12 file: %s', errors.strip()[:500])
    raise CertError('This file could not be read. Upload a .p12, .pfx or .pem certificate file.')


def _is_pem(data):
    return b'-----BEGIN ' in data


def _check_file(data):
    if not data:
        raise CertError('Choose a certificate file first.')
    if len(data) > MAX_FILE:
        raise CertError('That file is too large to be a certificate.')
    if data[:4] == b'\xfe\xed\xfe\xed':
        raise CertError('This is a Java .jks file. Use the .p12 version of the same certificate '
                        '(TAK Server makes both).')


class _Temp:
    """The uploaded bytes as a private temporary file, always removed afterwards."""
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        _make_dir()
        fd, self.path = tempfile.mkstemp(dir=DIR, prefix='.upload-')    # created readable by us only
        with os.fdopen(fd, 'wb') as f:
            f.write(self.data)
        return self.path

    def __exit__(self, *a):
        try:
            os.remove(self.path)
        except OSError:
            pass


def _make_dir():
    os.makedirs(DIR, exist_ok=True)
    try:
        os.chmod(DIR, 0o700)
    except OSError:
        pass


def _write(path, data):
    _make_dir()
    fd, tmp = tempfile.mkstemp(dir=DIR, prefix='.new-')
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
    os.replace(tmp, path)


def _cn(name):
    m = re.search(r'(?:^|,)\s*CN\s*=\s*((?:\\.|[^,\\])+)', name)
    return re.sub(r'\\(.)', r'\1', m.group(1).strip() if m else name.strip())


def _describe(cert_pem):
    with _Temp(cert_pem) as p:
        rc, out, _ = _run(['x509', '-in', p, '-noout', '-subject', '-issuer', '-enddate', '-nameopt', 'RFC2253,utf8,-esc_msb'])
    if rc != 0:
        raise CertError('This file does not contain a valid certificate.')
    d = {}
    for line in out.decode('utf-8', 'replace').splitlines():
        k, _, v = line.partition('=')
        d[k.strip()] = v.strip()
    info = {'name': _cn(d.get('subject', '')), 'issuer': _cn(d.get('issuer', ''))}
    try:
        info['expires'] = ssl.cert_time_to_seconds(d['notAfter'])
    except (KeyError, ValueError):
        info['expires'] = None
    return info


def _load_info():
    try:
        with open(INFO_FILE, encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_info(info):
    _write(INFO_FILE, json.dumps(info, indent=2).encode())


def import_ca(data, password=''):
    _check_file(data)
    if _is_pem(data):
        certs = _CERT_RE.findall(data)
    else:
        with _Temp(data) as p:
            rc, out, _ = _run(['x509', '-inform', 'DER', '-in', p, '-passin', 'env:COT_CERT_PASS'], password)   # plain .cer / .crt
            if rc != 0:
                out = _p12(p, password, '-nokeys')
        certs = _CERT_RE.findall(out)
    if not certs:
        raise CertError('No CA certificate was found in this file.')
    pem = b'\n'.join(certs) + b'\n'
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=pem.decode('ascii'))
    except (ssl.SSLError, ValueError):
        raise CertError('This file does not contain a valid CA certificate.')
    desc = dict(_describe(certs[0]), count=len(certs))
    with _lock:
        _write(CA_FILE, pem)
        info = _load_info()
        info['ca'] = desc
        _save_info(info)
    return desc


def import_client(data, password='', key_data=None):
    _check_file(data)
    if key_data:
        _check_file(key_data)
    if _is_pem(data):
        certs = _CERT_RE.findall(data)
        key_src = key_data or data
        if not _KEY_RE.search(key_src):
            raise CertError('The private key is missing. Upload the .p12 file, or add the .key file as well.')
        with _Temp(_KEY_RE.search(key_src).group(0)) as p:
            rc, key, _ = _run(['pkey', '-in', p, '-passin', 'env:COT_CERT_PASS'], password)
        if rc != 0:
            raise CertError('The private key could not be read. Check its password.')
    else:
        with _Temp(data) as p:
            key_out = _p12(p, password, '-nocerts', '-nodes')
            certs = _CERT_RE.findall(_p12(p, password, '-clcerts', '-nokeys'))
            certs += _CERT_RE.findall(_p12(p, password, '-cacerts', '-nokeys'))
        m = _KEY_RE.search(key_out)
        if not m:
            raise CertError('This file has no private key, so it is not a client certificate. '
                            'It may be the CA / truststore file.')
        key = m.group(0) + b'\n'
    if not certs:
        raise CertError('No client certificate was found in this file.')
    pem = b'\n'.join(certs) + b'\n'
    with _Temp(pem) as cp, _Temp(key) as kp:
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(cp, kp)
        except ssl.SSLError as e:
            if 'MISMATCH' in str(e).upper():
                raise CertError('The private key does not belong to this certificate.')
            raise CertError(f'This client certificate cannot be used: {e.reason or e}')
    desc = _describe(certs[0])
    with _lock:
        _write(KEY_FILE, key)
        _write(CERT_FILE, pem)
        info = _load_info()
        info['client'] = desc
        _save_info(info)
    return desc


def remove(kind):
    with _lock:
        for p in ((CA_FILE,) if kind == 'ca' else (CERT_FILE, KEY_FILE)):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
        info = _load_info()
        if info.pop(kind, None) is not None:
            _save_info(info)


def describe():
    """What is installed, for the web page. Never includes key material."""
    with _lock:
        info = _load_info()
        return {'ca': info.get('ca') if os.path.exists(CA_FILE) else None,
                'client': info.get('client') if os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE) else None}


def revision():
    """Changes whenever a certificate is replaced, so the relay reconnects."""
    out = []
    for p in (CA_FILE, CERT_FILE, KEY_FILE):
        try:
            out.append(os.stat(p).st_mtime_ns)
        except OSError:
            out.append(0)
    return tuple(out)


def make_context(check_name=False):
    with _lock:
        have = describe()
        if not have['ca'] or not have['client']:
            missing = ' and '.join(n for n, k in (('CA certificate', 'ca'), ('client certificate', 'client')) if not have[k])
            raise CertError(f'The secure connection needs a {missing}. Upload what is missing on the CoT page.')
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        # Like ATAK/WinTAK: the server must hold a certificate signed by the uploaded CA,
        # but its name is only compared when that is switched on (TAK Server certificates
        # rarely carry the address).
        ctx.check_hostname = bool(check_name)
        ctx.verify_mode = ssl.CERT_REQUIRED
        # TAK truststores often hold only the intermediate CA, without the root
        ctx.verify_flags |= getattr(ssl, 'VERIFY_X509_PARTIAL_CHAIN', 0x80000)
        ctx.verify_flags &= ~getattr(ssl, 'VERIFY_X509_STRICT', 0x20)
        try:
            ctx.load_verify_locations(CA_FILE)
            ctx.load_cert_chain(CERT_FILE, KEY_FILE)
        except (ssl.SSLError, OSError) as e:
            raise CertError(f'The saved certificates cannot be used ({e}). Upload them again.')
        return ctx


def explain(e):
    """Plain words for a TLS failure."""
    if isinstance(e, ssl.SSLCertVerificationError):
        why = (e.verify_message or '').lower()
        if 'mismatch' in why or 'not valid for' in why:
            return ("the server's certificate was made for a different name or address. Enter the address exactly as "
                    "it is in the certificate, or switch off \"Check the server's name\"")
        if 'expired' in why:
            return "the server's certificate has expired (or this device's clock is wrong)"
        if 'not yet valid' in why:
            return "the server's certificate is not valid yet - check this device's clock"
        return f"the server's certificate was not signed by the CA you uploaded ({e.verify_message})"
    text = str(e).upper()
    if 'EXPIRED' in text:
        return 'the server says this client certificate has expired'
    if 'REVOKED' in text:
        return 'the server says this client certificate was revoked'
    if 'ALERT' in text and ('CERTIFICATE' in text or 'UNKNOWN_CA' in text or 'ACCESS_DENIED' in text):
        return 'the server refused the client certificate'
    if 'WRONG_VERSION' in text or 'RECORD_LAYER' in text or 'HTTP_REQUEST' in text:
        return 'this port does not use TLS - check the port (usually 8089)'
    if isinstance(e, (ConnectionResetError, ConnectionAbortedError)) and e.errno:
        return 'the server closed the connection - it may not accept this client certificate'
    if isinstance(e, TimeoutError):
        return 'no answer'
    return getattr(e, 'reason', None) or getattr(e, 'strerror', None) or str(e) or 'connection closed'
