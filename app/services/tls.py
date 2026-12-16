"""
This material is based upon work supported by the United States Air Force under contract number FA8750-24-S-B079 (Prime Contractor Smart Information Flow Technologies (SIFT)).  Any opinions, findings and conclusions or recommendations expressed in this material are those of the author(s) and do not necessarily reflect the views of the United States Air Force.
 Copyright (c) 2026 RTX BBN Technologies. Licensed to US Government with unlimited rights.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.
This is distributed in the hope that it will be useful, but without any warranty, without even the implied warranty of merchantability or fitness for a particular purpose.  See the GNU General Public License for more details. https://www.gnu.org/licenses/

TLS Certificate Management Service

Handles:
- Let's Encrypt certificate acquisition via certbot
- Self-signed certificate generation
- Certificate status checking
- RTSPS + HTTPS configuration
"""
import ipaddress
import os
import json
import platform
import re
import socket
import ssl
import subprocess
import shutil
import tempfile
import logging
from datetime import datetime, timezone

from app.config import DATA_DIR

logger = logging.getLogger(__name__)

# Paths
CERTS_DIR = os.environ.get('ACTIVE_CERTS_DIR', '/opt/app/certs')
LETSENCRYPT_DIR = '/etc/letsencrypt'
TLS_SETTINGS_FILE = os.path.join(DATA_DIR, 'tls_settings.json')

# Defaults
DEFAULT_TLS_SETTINGS = {
    'rtsps_enabled': False,
    'cert_type': 'none',     # none | self-signed | letsencrypt
    'letsencrypt_domain': '',
    'letsencrypt_email': '',
}


def _load_tls_settings() -> dict:
    settings = dict(DEFAULT_TLS_SETTINGS)
    try:
        if os.path.exists(TLS_SETTINGS_FILE):
            with open(TLS_SETTINGS_FILE, 'r') as f:
                settings.update(json.load(f))
    except Exception as e:
        logger.error(f"Error loading TLS settings: {e}")
    return settings


def _save_tls_settings(settings: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(TLS_SETTINGS_FILE, 'w') as f:
        json.dump(settings, f, indent=2)


def get_tls_settings() -> dict:
    return _load_tls_settings()


def update_tls_settings(data: dict) -> dict:
    settings = _load_tls_settings()
    for key in DEFAULT_TLS_SETTINGS:
        if key in data:
            settings[key] = data[key]
    _save_tls_settings(settings)
    return settings


# ------------------------------------------------------------------
# Certificate status
# ------------------------------------------------------------------

def get_cert_status() -> dict:
    """Check current certificate status."""
    cert_path = os.path.join(CERTS_DIR, 'server.crt')
    key_path = os.path.join(CERTS_DIR, 'server.key')

    status = {
        'cert_exists': os.path.exists(cert_path),
        'key_exists': os.path.exists(key_path),
        'cert_type': 'none',
        'subject': None,
        'issuer': None,
        'expires': None,
        'valid': False,
    }

    settings = _load_tls_settings()
    status['cert_type'] = settings.get('cert_type', 'none')
    status['rtsps_enabled'] = settings.get('rtsps_enabled', False)

    if status['cert_exists']:
        try:
            result = subprocess.run(
                ['openssl', 'x509', '-in', cert_path, '-noout',
                 '-subject', '-issuer', '-enddate', '-checkend', '0'],
                capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.strip().split('\n'):
                if line.startswith('subject='):
                    status['subject'] = line.replace('subject=', '').strip()
                elif line.startswith('issuer='):
                    status['issuer'] = line.replace('issuer=', '').strip()
                elif line.startswith('notAfter='):
                    status['expires'] = line.replace('notAfter=', '').strip()
            status['valid'] = (result.returncode == 0)
            status['names'] = cert_names(cert_path)
            # The certificate made on first start isn't recorded in the settings
            if status['cert_type'] == 'none' and status['subject'] and status['subject'] == status['issuer']:
                status['cert_type'] = 'self-signed'
        except Exception as e:
            logger.warning(f"Could not read cert details: {e}")

    return status


# ------------------------------------------------------------------
# Self-signed certificate generation
# ------------------------------------------------------------------

_NAME_RE = re.compile(r'^(\*\.)?[A-Za-z0-9_]([A-Za-z0-9_-]{0,62})(\.[A-Za-z0-9_]([A-Za-z0-9_-]{0,62}))*$')


def cert_names(cert_path: str) -> list:
    """The addresses (subjectAltName) a certificate is valid for."""
    r = subprocess.run(['openssl', 'x509', '-in', cert_path, '-noout', '-ext', 'subjectAltName'],
                       capture_output=True, text=True, timeout=5)
    return re.findall(r'(?:DNS|IP Address):([^,\s]+)', r.stdout)


def this_computer_names() -> list:
    """Names and IPv4 addresses other devices can reach this computer at."""
    names = []
    host = socket.gethostname()
    if _NAME_RE.match(host):
        names += [host] if '.' in host else [host, f'{host}.local']
    ips = []
    try:
        if platform.system() == 'Windows':
            ips = [a[4][0] for a in socket.getaddrinfo(host, None, socket.AF_INET)]
        else:
            out = subprocess.run(['ip', '-o', '-4', 'addr', 'show', 'up'],
                                 capture_output=True, text=True, timeout=5).stdout
            ips = [m[1] for m in re.findall(r'^\d+:\s+(\S+)\s+inet\s+([\d.]+)/', out, re.M)
                   if not re.match(r'(lo|docker|veth|br-)', m[0])]
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f'Could not list this computer\'s addresses: {e}')
    names += [i for i in ips if not i.startswith(('127.', '169.254.'))]
    return list(dict.fromkeys(names))


def clean_names(names) -> list:
    """Validate addresses for a certificate. Raises ValueError with a message for the user."""
    if isinstance(names, str):
        names = re.split(r'[\s,;]+', names)
    out = []
    for n in names or []:
        n = str(n).strip()
        if not n:
            continue
        try:
            n = str(ipaddress.ip_address(n.strip('[]')))
        except ValueError:
            if len(n) > 253 or not _NAME_RE.match(n):
                raise ValueError(f'"{n[:80]}" is not a valid name or IP address. '
                                 'Leave out http:// and the port.')
        if n not in out:
            out.append(n)
    if len(out) > 50:
        raise ValueError('Enter at most 50 addresses.')
    return out


def check_pair(cert_path: str, key_path: str):
    """Return an error message if the certificate and key can't be used together, else None."""
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_path, key_path, password=lambda: '')
        return None
    except (ssl.SSLError, OSError, ValueError) as e:
        if 'MISMATCH' in str(e).upper():
            return 'The private key does not belong to this certificate.'
        return 'The certificate or private key cannot be read. Both must be PEM files, and the key must not have a passphrase.'


def install_pair(new_cert: str, new_key: str):
    """Check a new certificate and key, then put them in place of the current ones (which are backed up)."""
    err = check_pair(new_cert, new_key)
    if err:
        raise ValueError(err)
    os.makedirs(CERTS_DIR, exist_ok=True)
    cert_path = os.path.join(CERTS_DIR, 'server.crt')
    key_path = os.path.join(CERTS_DIR, 'server.key')
    _backup_cert(cert_path, key_path)
    shutil.copyfile(new_key, key_path)
    os.chmod(key_path, 0o600)
    shutil.copyfile(new_cert, cert_path)
    os.chmod(cert_path, 0o644)


def generate_self_signed(names=None, days: int = 3650) -> dict:
    """Make a self-signed certificate valid for `names` (default: this computer's addresses)."""
    try:
        names = clean_names(names) or this_computer_names()
    except ValueError as e:
        return {'success': False, 'error': str(e)}
    names = list(dict.fromkeys(names + ['localhost', '127.0.0.1']))

    def san(n):
        try:
            ipaddress.ip_address(n)
            return f'IP:{n}'
        except ValueError:
            return f'DNS:{n}'

    with tempfile.TemporaryDirectory() as tmp:
        cnf, crt, key = (os.path.join(tmp, f) for f in ('req.cnf', 'server.crt', 'server.key'))
        # CA:FALSE: a device told to trust this certificate trusts this
        # restreamer only, not other certificates made with its key.
        with open(cnf, 'w') as f:
            f.write('[req]\nprompt = no\ndistinguished_name = dn\nx509_extensions = ext\n'
                    '[dn]\nCN = TAK Video Restreamer\n'
                    '[ext]\nbasicConstraints = critical,CA:FALSE\n'
                    'keyUsage = critical,digitalSignature,keyEncipherment\n'
                    'extendedKeyUsage = serverAuth\nsubjectKeyIdentifier = hash\n'
                    f'subjectAltName = {",".join(san(n) for n in names)}\n')
        try:
            r = subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-sha256',
                                '-days', str(days), '-config', cnf, '-keyout', key, '-out', crt],
                               capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                return {'success': False, 'error': f'openssl error: {r.stderr[-500:]}'}
            install_pair(crt, key)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return {'success': False, 'error': f'Could not make the certificate: {e}'}

    update_tls_settings({'cert_type': 'self-signed'})
    logger.info(f"Self-signed certificate generated for {', '.join(names)}")
    return {'success': True, 'names': names,
            'message': 'Certificate made. The web page uses it now; encrypted video (RTSPS) uses it after a restart.'}


def prepare_https() -> dict:
    """Make sure there is a usable certificate for the web page."""
    cert_path = os.path.join(CERTS_DIR, 'server.crt')
    key_path = os.path.join(CERTS_DIR, 'server.key')
    if os.path.exists(cert_path) and os.path.exists(key_path):
        err = check_pair(cert_path, key_path)
        own = get_tls_settings().get('cert_type') in ('custom', 'letsencrypt')
        if not err and (own or cert_names(cert_path)):
            return {'success': True}
        if err:
            logger.error(f'The certificate in {CERTS_DIR} cannot be used ({err}) '
                         'Making a self-signed one instead; the old files are kept as .backup files.')
    # None yet, unusable, or the one from first start, which browsers can't match to an address
    return generate_self_signed()


# ------------------------------------------------------------------
# Let's Encrypt
# ------------------------------------------------------------------

def request_letsencrypt(domain: str, email: str) -> dict:
    """
    Request a Let's Encrypt certificate using certbot standalone mode.
    Port 80 must be accessible from the internet.
    """
    if not domain:
        return {'success': False, 'error': 'Domain is required'}
    if not email:
        return {'success': False, 'error': 'Email is required for Let\'s Encrypt'}

    # Check certbot is available
    try:
        subprocess.run(['certbot', '--version'], capture_output=True, timeout=5, check=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {'success': False, 'error': 'certbot is not installed. Install it in the Docker image.'}

    logger.info(f"Requesting Let's Encrypt certificate for {domain}")

    # --standalone binds port 80 inside the container to serve the ACME
    # HTTP-01 challenge.  Port 80 must be mapped in docker-compose.yml
    # (add "- '80:80'" under ports:) and reachable from the internet.
    # --cert-path / --key-path are not valid certbot certonly options;
    # certs are always written to /etc/letsencrypt/live/{domain}/ and
    # copied to CERTS_DIR below.
    result = subprocess.run([
        'certbot', 'certonly',
        '--standalone',
        '--non-interactive',
        '--agree-tos',
        '--email', email,
        '-d', domain,
    ], capture_output=True, text=True, timeout=120)

    if result.returncode != 0:
        logger.error(f"certbot error: {result.stderr}")
        return {'success': False, 'error': f'certbot failed: {result.stderr[-500:]}'}

    # Copy LE certs to our certs dir
    le_live = os.path.join(LETSENCRYPT_DIR, 'live', domain)
    if os.path.isdir(le_live):
        _backup_cert(
            os.path.join(CERTS_DIR, 'server.crt'),
            os.path.join(CERTS_DIR, 'server.key'),
        )
        shutil.copy2(os.path.join(le_live, 'fullchain.pem'), os.path.join(CERTS_DIR, 'server.crt'))
        shutil.copy2(os.path.join(le_live, 'privkey.pem'), os.path.join(CERTS_DIR, 'server.key'))
        os.chmod(os.path.join(CERTS_DIR, 'server.key'), 0o600)

    settings = _load_tls_settings()
    settings['cert_type'] = 'letsencrypt'
    settings['letsencrypt_domain'] = domain
    settings['letsencrypt_email'] = email
    _save_tls_settings(settings)

    logger.info(f"Let's Encrypt certificate obtained for {domain}")
    return {
        'success': True,
        'message': f'Certificate obtained for {domain}. The web page uses it now; encrypted video (RTSPS) uses it after a restart.',
    }


def renew_letsencrypt() -> dict:
    """Renew Let's Encrypt certificates."""
    try:
        subprocess.run(['certbot', '--version'], capture_output=True, timeout=5, check=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {'success': False, 'error': 'certbot not installed'}

    settings = _load_tls_settings()
    domain = settings.get('letsencrypt_domain', '')
    if not domain:
        return {'success': False, 'error': 'No Let\'s Encrypt domain configured'}

    result = subprocess.run(
        ['certbot', 'renew', '--non-interactive'],
        capture_output=True, text=True, timeout=120,
    )

    if result.returncode != 0:
        return {'success': False, 'error': f'Renewal failed: {result.stderr[-500:]}'}

    # Copy renewed certs
    le_live = os.path.join(LETSENCRYPT_DIR, 'live', domain)
    if os.path.isdir(le_live):
        shutil.copy2(os.path.join(le_live, 'fullchain.pem'), os.path.join(CERTS_DIR, 'server.crt'))
        shutil.copy2(os.path.join(le_live, 'privkey.pem'), os.path.join(CERTS_DIR, 'server.key'))
        os.chmod(os.path.join(CERTS_DIR, 'server.key'), 0o600)

    logger.info("Let's Encrypt certificate renewed")
    return {'success': True, 'message': 'Certificates renewed successfully.'}


# ------------------------------------------------------------------
# MediaMTX RTSPS config management
# ------------------------------------------------------------------

def get_mediamtx_rtsps_snippet(enabled: bool) -> str:
    """Return the RTSPS section for mediamtx.yml."""
    if enabled:
        return (
            f"rtspsAddress: 0.0.0.0:8555\n"
            f"rtspEncryption: optional\n"
            f"rtspServerCert: {os.path.join(CERTS_DIR, 'server.crt')}\n"
            f"rtspServerKey: {os.path.join(CERTS_DIR, 'server.key')}\n"
        )
    return (
        "# rtspsAddress: 0.0.0.0:8555\n"
        "# rtspEncryption: optional\n"
    )


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _backup_cert(cert_path: str, key_path: str):
    """Backup existing cert/key files."""
    ts = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    for path in (cert_path, key_path):
        if os.path.exists(path):
            try:
                shutil.move(path, f'{path}.backup.{ts}')
            except Exception as e:
                logger.warning(f"Could not backup {path}: {e}")
