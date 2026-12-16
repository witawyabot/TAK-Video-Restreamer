"""
This material is based upon work supported by the United States Air Force under contract number FA8750-24-S-B079 (Prime Contractor Smart Information Flow Technologies (SIFT)).  Any opinions, findings and conclusions or recommendations expressed in this material are those of the author(s) and do not necessarily reflect the views of the United States Air Force.
 Copyright (c) 2026 RTX BBN Technologies. Licensed to US Government with unlimited rights.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.
This is distributed in the hope that it will be useful, but without any warranty, without even the implied warranty of merchantability or fitness for a particular purpose.  See the GNU General Public License for more details. https://www.gnu.org/licenses/

Authentication module - Flask-Login based session auth + API key support

Credentials come from environment variables:
  ADMIN_USERNAME  (default: admin)
  ADMIN_PASSWORD  (default: changeme)

API keys are stored in DATA_DIR/api_keys.json
"""
import os
import json
import hmac
import secrets
import hashlib
import logging
import functools
import re
import threading
import time
from datetime import datetime, timezone

from flask import g, has_request_context, request, jsonify, redirect, url_for
from flask_login import LoginManager, UserMixin, login_user, logout_user, current_user, login_required

from app.config import DATA_DIR

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# User model
# ---------------------------------------------------------------------------

class User(UserMixin):
    """Simple user model backed by environment variables."""
    def __init__(self, user_id, username, is_default_password=False):
        self.id = user_id
        self.username = username
        self.is_default_password = is_default_password

    def get_id(self):
        # The marker is part of every sign-in cookie, so changing it ends them all
        return f'{self.id}:{_session_marker}'


# Every sign-in carries this marker. It changes with the password and with
# "Sign out everywhere", which makes all earlier sign-ins (also copied ones) invalid.
_MARKER_FILE = os.path.join(DATA_DIR, 'session_marker')
_on_sessions_ended = []      # called after every sign-in was cancelled


def _new_marker():
    marker = secrets.token_hex(16)
    write_private(_MARKER_FILE, marker)
    return marker


def write_private(path, text):
    """Write a file that only the account running the app should read, atomically."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(tmp, path)


def protect_secret_files():
    """Linux: settings, passwords and keys in DATA_DIR are for the owner only. (Windows:
    run-local.ps1 limits the whole folder.) Recordings and other folders are left alone."""
    if os.name == 'nt' or not os.path.isdir(DATA_DIR):
        return
    for entry in os.scandir(DATA_DIR):
        try:
            if entry.is_symlink():
                continue
            if entry.is_file():
                os.chmod(entry.path, 0o600)
            elif entry.name in ('vpn', 'cot_tls'):
                os.chmod(entry.path, 0o700)
        except OSError as e:
            logger.warning(f'Could not limit access to {entry.path}: {e}')


def _load_marker():
    try:
        with open(_MARKER_FILE, encoding='utf-8') as f:
            marker = f.read().strip()
        if re.fullmatch(r'[0-9a-f]{32}', marker):
            return marker
    except OSError:
        pass
    try:
        return _new_marker()
    except OSError as e:
        logger.error(f"Could not write {_MARKER_FILE}: {e}")
        return secrets.token_hex(16)      # sign-ins then last until the next restart


_session_marker = _load_marker()


def end_all_sessions():
    """Cancel every existing sign-in."""
    global _session_marker
    _session_marker = _new_marker()
    for fn in _on_sessions_ended:
        try:
            fn()
        except Exception as e:
            logger.warning(f'Could not close live connections: {e}')


# Resolve admin credentials from env
ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME', 'admin')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'changeme')

# A password changed from the web UI is saved (salted PBKDF2 hash) here and
# takes precedence over ADMIN_PASSWORD.
_PASSWORD_FILE = os.path.join(DATA_DIR, 'admin_password.json')
_PBKDF2_ROUNDS = 240000
MIN_PASSWORD_LEN = 8


def _load_saved_password():
    try:
        with open(_PASSWORD_FILE, 'r', encoding='utf-8') as f:
            d = json.load(f)
        if d.get('hash') and d.get('salt'):
            return d
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.error(f"Could not read {_PASSWORD_FILE}: {e}")
    return None


_saved_password = _load_saved_password()


def _pbkdf2(password, salt_hex, rounds):
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt_hex), rounds).hex()


def is_default_password():
    """True while the admin still uses the shipped default password."""
    return _saved_password is None and ADMIN_PASSWORD == 'changeme'


def _password_ok(password):
    if _saved_password:
        got = _pbkdf2(password, _saved_password['salt'], int(_saved_password.get('rounds', _PBKDF2_ROUNDS)))
        return hmac.compare_digest(got, _saved_password['hash'])
    return hmac.compare_digest(password.encode('utf-8'), ADMIN_PASSWORD.encode('utf-8'))


def set_admin_password(new_password):
    """Save a new admin password (hashed). Returns an error message or None."""
    global _saved_password
    if not isinstance(new_password, str) or len(new_password) < MIN_PASSWORD_LEN:
        return f'The new password must be at least {MIN_PASSWORD_LEN} characters.'
    if len(new_password) > 200:
        return 'The new password is too long.'
    if new_password == 'changeme':
        return 'Choose a password other than the default.'
    salt = secrets.token_hex(16)
    rec = {'salt': salt, 'rounds': _PBKDF2_ROUNDS, 'hash': _pbkdf2(new_password, salt, _PBKDF2_ROUNDS),
           'changed': datetime.now(timezone.utc).isoformat()}
    write_private(_PASSWORD_FILE, json.dumps(rec))
    _saved_password = rec
    _admin_user.is_default_password = False
    end_all_sessions()
    return None


# In-memory user store (single admin user)
_admin_user = User('1', ADMIN_USERNAME, is_default_password=is_default_password())


def _get_user_by_id(user_id):
    if isinstance(user_id, str) and hmac.compare_digest(user_id.encode('utf-8'), _admin_user.get_id().encode('utf-8')):
        return _admin_user
    return None


# ---------------------------------------------------------------------------
# Limit on password guesses (login page, Basic sign-in and the password change)
# ---------------------------------------------------------------------------

MAX_FAILURES = 5          # wrong passwords from one address ...
FAILURE_WINDOW = 60       # ... within this many seconds, then it has to wait
_failures = {}            # address -> times of the recent wrong passwords
_failures_lock = threading.Lock()


class TooManyAttempts(Exception):
    def __init__(self, wait):
        super().__init__(f'Too many wrong passwords. Try again in {wait} seconds.')
        self.wait = wait


def _recent_failures(addr, now):
    times = [t for t in _failures.get(addr, ()) if now - t < FAILURE_WINDOW]
    if times:
        _failures[addr] = times
    else:
        _failures.pop(addr, None)
    return times


def guarded(check):
    """Run a password check for the current request, unless its address has to wait.

    A try is counted before the password is checked, so many requests sent at the
    same moment can't slip past the limit. The right password clears the count.
    """
    addr = request.remote_addr or '?'
    now = time.monotonic()
    with _failures_lock:
        times = _recent_failures(addr, now)
        if len(times) >= MAX_FAILURES:
            raise TooManyAttempts(max(1, int(FAILURE_WINDOW - (now - times[0])) + 1))
        _failures.setdefault(addr, []).append(now)
        if len(_failures) > 10000:
            for a in list(_failures):
                _recent_failures(a, now)
    result = check()
    if result:
        with _failures_lock:
            _failures.pop(addr, None)
    return result


def _check_credentials(username, password):
    """Return User or None. Uses constant-time comparison to resist timing attacks."""
    if not isinstance(username, str) or not isinstance(password, str):
        return None
    user_ok = hmac.compare_digest(username.encode('utf-8'), ADMIN_USERNAME.encode('utf-8'))
    pass_ok = _password_ok(password)
    if user_ok and pass_ok:
        return _admin_user
    return None


# ---------------------------------------------------------------------------
# API key helpers
# ---------------------------------------------------------------------------

_API_KEYS_FILE = os.path.join(DATA_DIR, 'api_keys.json')


def _load_api_keys() -> dict:
    """Return {key_hash: {name, created}} dict."""
    try:
        if os.path.exists(_API_KEYS_FILE):
            with open(_API_KEYS_FILE, 'r') as f:
                return json.load(f)
    except Exception as e:
        logger.error(f"Error loading API keys: {e}")
    return {}


def _save_api_keys(keys: dict):
    write_private(_API_KEYS_FILE, json.dumps(keys, indent=2))


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def generate_api_key(name: str) -> str:
    """Generate a new API key, persist the hash, return the raw key."""
    raw_key = f"tvr_{secrets.token_hex(24)}"
    keys = _load_api_keys()
    keys[_hash_key(raw_key)] = {
        'name': name,
        'created': datetime.now(timezone.utc).isoformat(),
    }
    _save_api_keys(keys)
    logger.info(f"API key created: {name}")
    return raw_key


def revoke_api_key(key_hash: str) -> bool:
    """Revoke an API key by its hash."""
    keys = _load_api_keys()
    if key_hash in keys:
        name = keys[key_hash]['name']
        del keys[key_hash]
        _save_api_keys(keys)
        logger.info(f"API key revoked: {name}")
        return True
    return False


def list_api_keys() -> list:
    """List API keys (hashes + metadata, never the raw key)."""
    keys = _load_api_keys()
    return [{'hash': h, **meta} for h, meta in keys.items()]


def _validate_api_key(raw_key: str) -> bool:
    """Check if a raw API key is valid."""
    h = _hash_key(raw_key)
    return h in _load_api_keys()


# ---------------------------------------------------------------------------
# Auth-required decorator that also accepts API keys & Basic auth
# ---------------------------------------------------------------------------

def authenticate_request():
    """How the current request is signed in: 'session', 'key', 'basic' or None.

    Raises TooManyAttempts when the address has sent too many wrong passwords.
    The answer is kept for the request, so a password is checked only once.
    """
    if 'signed_in_by' not in g:
        how = None
        if current_user.is_authenticated:
            how = 'session'
        else:
            api_key = request.headers.get('X-API-Key')
            auth = request.authorization
            if api_key and _validate_api_key(api_key):
                how = 'key'
            elif auth and auth.type == 'basic' and guarded(
                    lambda: _check_credentials(auth.username, auth.password)):
                how = 'basic'
        g.signed_in_by = how
    return g.signed_in_by


def auth_required(f):
    """
    Protect a route. Accepts:
      1. Flask-Login session cookie
      2. X-API-Key header
      3. Basic auth header  (username:password)
    Unauthenticated browser requests redirect to /login.
    Unauthenticated API requests get 401.
    """
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if authenticate_request():
            return f(*args, **kwargs)
        if _wants_json():
            return jsonify({'error': 'Authentication required'}), 401
        return redirect(url_for('login_page'))

    return decorated


# What an API key may not do: anything that would let whoever holds it take over
# the restreamer for good, or open it to another network.
_KEY_FORBIDDEN = ('/api/auth/', '/api/vpn', '/api/tls', '/api/settings/certificates', '/api/cot/cert')


def key_may_use(method, path):
    if path in ('/api/auth/me', '/api/auth/status'):
        return True
    if path.startswith('/api/auth/'):
        return False
    return method in ('GET', 'HEAD', 'OPTIONS') or not path.startswith(_KEY_FORBIDDEN)


def _wants_json():
    """Heuristic: is this an API/XHR call?"""
    if request.path.startswith('/api/'):
        return True
    accept = request.headers.get('Accept', '')
    if 'application/json' in accept:
        return True
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return True
    return False


# ---------------------------------------------------------------------------
# Audit logging
# ---------------------------------------------------------------------------

_AUDIT_LOG_FILE = os.path.join(DATA_DIR, 'audit.log')


AUDIT_MAX_BYTES = 5 * 1024 * 1024
AUDIT_KEEP = 3                       # older files: audit.log.1 ... audit.log.3
_audit_lock = threading.Lock()


def _one_line(value, limit):
    """No line breaks or control characters, so one entry can't pretend to be several."""
    text = ''.join(c if c.isprintable() else ' ' for c in str(value))
    return text if len(text) <= limit else text[:limit] + '...'


def _rotate_audit():
    try:
        if os.path.getsize(_AUDIT_LOG_FILE) < AUDIT_MAX_BYTES:
            return
    except OSError:
        return
    for i in range(AUDIT_KEEP, 0, -1):
        src = _AUDIT_LOG_FILE if i == 1 else f'{_AUDIT_LOG_FILE}.{i - 1}'
        if os.path.exists(src):
            os.replace(src, f'{_AUDIT_LOG_FILE}.{i}')


def audit_log(action: str, detail: str = '', user: str = ''):
    """Append a line to the audit log file."""
    if not user:
        try:
            if current_user.is_authenticated:
                user = current_user.username
        except Exception:
            pass
        if not user:
            user = request.remote_addr if has_request_context() else 'system'
    ts = datetime.now(timezone.utc).isoformat()
    line = f"{ts} | {_one_line(user, 80)} | {_one_line(action, 80)} | {_one_line(detail, 1000)}\n"
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with _audit_lock:
            _rotate_audit()
            with open(_AUDIT_LOG_FILE, 'a', encoding='utf-8') as f:
                f.write(line)
    except Exception as e:
        logger.error(f"Audit log write error: {e}")


def read_audit_log(lines: int = 200) -> list:
    """Return the last N lines of the audit log."""
    try:
        if not os.path.exists(_AUDIT_LOG_FILE):
            return []
        with open(_AUDIT_LOG_FILE, 'r', encoding='utf-8', errors='replace') as f:
            all_lines = f.readlines()
        return [l.strip() for l in all_lines[-lines:]]
    except Exception as e:
        logger.error(f"Audit log read error: {e}")
        return []


# ---------------------------------------------------------------------------
# Init function called from create_app
# ---------------------------------------------------------------------------

login_manager = LoginManager()


def init_auth(app):
    """Initialize Flask-Login on the app."""
    login_manager.init_app(app)
    login_manager.login_view = 'login_page'

    @login_manager.user_loader
    def load_user(user_id):
        return _get_user_by_id(user_id)

    @app.errorhandler(TooManyAttempts)
    def too_many_attempts(e):
        resp = jsonify({'error': str(e)})
        resp.status_code = 429
        resp.headers['Retry-After'] = str(e.wait)
        return resp

    if is_default_password():
        logger.warning("=" * 60)
        logger.warning("DEFAULT ADMIN PASSWORD IN USE — CHANGE IMMEDIATELY")
        logger.warning("Nothing else works until a new password is set in the web UI")
        logger.warning("=" * 60)
