"""
This material is based upon work supported by the United States Air Force under contract number FA8750-24-S-B079 (Prime Contractor Smart Information Flow Technologies (SIFT)).  Any opinions, findings and conclusions or recommendations expressed in this material are those of the author(s) and do not necessarily reflect the views of the United States Air Force.
 Copyright (c) 2026 RTX BBN Technologies. Licensed to US Government with unlimited rights.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.
This is distributed in the hope that it will be useful, but without any warranty, without even the implied warranty of merchantability or fitness for a particular purpose.  See the GNU General Public License for more details. https://www.gnu.org/licenses/

Auth API Blueprint — login/logout, API key management, audit log viewer
"""
import logging
from flask import Blueprint, request, jsonify

from flask_login import login_user, logout_user, current_user

from app.auth import (
    _check_credentials, auth_required, audit_log, read_audit_log,
    generate_api_key, revoke_api_key, list_api_keys,
    is_default_password, set_admin_password, _password_ok, ADMIN_USERNAME, guarded, end_all_sessions,
)

logger = logging.getLogger(__name__)

auth_bp = Blueprint('auth', __name__)


# ------------------------------------------------------------------
# Login / logout
# ------------------------------------------------------------------

@auth_bp.route('/api/auth/login', methods=['POST'])
def login():
    """Authenticate and create session."""
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    username = data.get('username', '')
    password = data.get('password', '')

    user = guarded(lambda: _check_credentials(username, password))
    if user:
        login_user(user, remember=True)
        audit_log('login', f'User logged in', user=username)
        return jsonify({
            'success': True,
            'redirect': '/',
            'default_password': is_default_password(),
        })

    audit_log('login_failed', f'Failed attempt for user: {username}', user=request.remote_addr)
    logger.warning(f"Failed login attempt for user {str(username)[:80]!r} from {request.remote_addr}")
    return jsonify({'error': 'Invalid username or password'}), 401


@auth_bp.route('/api/auth/logout', methods=['POST'])
@auth_required
def logout():
    """End session."""
    audit_log('logout', 'User logged out')
    logout_user()
    return jsonify({'success': True})


@auth_bp.route('/api/auth/logout-all', methods=['POST'])
@auth_required
def logout_all():
    """Cancel every sign-in, on every device. API keys keep working."""
    audit_log('logout_all', 'Signed out everywhere')
    end_all_sessions()
    logout_user()
    return jsonify({'success': True})


@auth_bp.route('/api/auth/status', methods=['GET'])
def auth_status():
    """Public endpoint. Only someone signed in is told about the default password."""
    signed_in = current_user.is_authenticated
    return jsonify({
        'authenticated': signed_in,
        'default_password': is_default_password() if signed_in else False,
        'username': current_user.username if signed_in else None,
    })


@auth_bp.route('/api/auth/me', methods=['GET'])
@auth_required
def auth_me():
    """Return current user info."""
    return jsonify({
        'username': current_user.username if current_user.is_authenticated else ADMIN_USERNAME,
        'default_password': is_default_password(),
    })


@auth_bp.route('/api/auth/password', methods=['POST'])
@auth_required
def change_password():
    """Change the admin password. Body: {current, new}."""
    data = request.get_json(silent=True) or {}
    current = data.get('current', '')
    if not isinstance(current, str) or not guarded(lambda: _password_ok(current)):
        return jsonify({'error': 'The current password is not correct.'}), 400
    new = data.get('new', '')
    if isinstance(new, str) and isinstance(current, str) and new == current:
        return jsonify({'error': 'The new password must be different from the current one.'}), 400
    err = set_admin_password(new)
    if err:
        return jsonify({'error': err}), 400
    audit_log('password_changed', 'Admin password changed; all other sign-ins were cancelled')
    if current_user.is_authenticated:
        login_user(current_user._get_current_object(), remember=True)   # keep this browser signed in
    return jsonify({'success': True})


# ------------------------------------------------------------------
# API key management
# ------------------------------------------------------------------

@auth_bp.route('/api/auth/keys', methods=['GET'])
@auth_required
def get_api_keys():
    """List all API keys (hash + name + created, never the raw key)."""
    return jsonify({'keys': list_api_keys()})


@auth_bp.route('/api/auth/keys', methods=['POST'])
@auth_required
def create_api_key():
    """Generate a new API key. Returns the raw key ONCE."""
    data = request.get_json() or {}
    name = data.get('name', 'unnamed')
    if not isinstance(name, str) or not name.strip() or len(name) > 64:
        return jsonify({'error': 'Key name required (max 64 chars)'}), 400

    raw_key = generate_api_key(name)
    audit_log('api_key_created', f'Key created: {name}')
    return jsonify({
        'success': True,
        'key': raw_key,
        'name': name,
        'note': 'Save this key — it cannot be retrieved again.',
    })


@auth_bp.route('/api/auth/keys/<key_hash>', methods=['DELETE'])
@auth_required
def delete_api_key(key_hash):
    """Revoke an API key by hash."""
    if revoke_api_key(key_hash):
        audit_log('api_key_revoked', f'Key revoked: {key_hash[:12]}...')
        return jsonify({'success': True})
    return jsonify({'error': 'Key not found'}), 404


# ------------------------------------------------------------------
# Audit log viewer
# ------------------------------------------------------------------

@auth_bp.route('/api/audit', methods=['GET'])
@auth_required
def get_audit_log():
    """Return recent audit log entries."""
    lines = max(1, min(request.args.get('lines', 200, type=int), 1000))
    return jsonify({'entries': read_audit_log(lines)})
