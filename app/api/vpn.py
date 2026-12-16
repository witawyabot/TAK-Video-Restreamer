"""
VPN setup from the web page (Linux / Raspberry Pi Docker install).

The user pastes a WireGuard or OpenVPN configuration, a ZeroTier network ID or a
Cloudflare WARP mdm.xml file. This saves it (checked and cleaned) under DATA_DIR/vpn/;
the VPN manager container (vpn_agent.py) does the connecting and reports back
through DATA_DIR/vpn/status.json.

  GET    /api/vpn                     everything the page shows
  PUT    /api/vpn/<kind>              save a configuration and connect
  POST   /api/vpn/<kind>/connect      turn on
  POST   /api/vpn/<kind>/disconnect   turn off (keeps the configuration)
  DELETE /api/vpn/<kind>              forget the configuration
"""
import os
import threading
import time

from flask import Blueprint, jsonify, request

from app.auth import audit_log
from app.config import DATA_DIR

import vpn_agent as va

va.set_data_dir(DATA_DIR)

vpn_bp = Blueprint('vpn', __name__)
_lock = threading.Lock()

LABELS = {'wireguard': 'WireGuard', 'openvpn': 'OpenVPN', 'zerotier': 'ZeroTier',
          'warp': 'Cloudflare WARP'}


def vpn_available():
    """Only the Docker install runs the VPN manager next to the web server."""
    return os.environ.get('VPN_MANAGER', '').lower() in ('1', 'true', 'yes')


def _agent_status():
    st = va.read_json(va.STATUS_FILE, {})
    hb = (st.get('agent') or {}).get('heartbeat') or 0
    return st, (time.time() - hb) < 20


def _save_state(kind, **changes):
    with _lock:
        state = va.load_state()
        state[kind].update(changes)
        va.write_json(va.STATE_FILE, state)
        return state[kind]


def _bad_kind(kind):
    return kind not in va.KINDS


@vpn_bp.route('/api/vpn', methods=['GET'])
def vpn_overview():
    status, agent_ok = _agent_status()
    state = va.load_state()
    kinds = []
    for k in va.KINDS:
        summary = va.summarize(k)
        s = (status.get('kinds') or {}).get(k) or {}
        if not agent_ok:
            s = {'state': 'unknown', 'message': 'The VPN manager is not running.'}
        kinds.append({'kind': k, 'label': LABELS[k], 'configured': summary is not None,
                      'enabled': state[k]['enabled'], 'summary': summary, 'status': s})
    return jsonify({'available': vpn_available(), 'agent_running': agent_ok, 'kinds': kinds})


@vpn_bp.route('/api/vpn/<kind>', methods=['PUT'])
def vpn_save(kind):
    if _bad_kind(kind):
        return jsonify({'error': 'Unknown VPN type'}), 404
    if not vpn_available():
        return jsonify({'error': 'VPN setup is only available on the Linux / Raspberry Pi install.'}), 501
    body = request.get_json(silent=True) or {}
    try:
        clean, warnings, summary = va.SANITIZERS[kind](body.get('config'))
    except va.ConfigError as e:
        return jsonify({'error': str(e)}), 400

    if kind == 'openvpn':
        user = (body.get('username') or '').strip()
        pw = body.get('password') or ''
        if user or pw:
            if not user or not pw:
                return jsonify({'error': 'Enter both the user name and the password.'}), 400
            if '\n' in user or '\n' in pw or len(user) > 256 or len(pw) > 1024:
                return jsonify({'error': 'The user name or password is not valid.'}), 400
        elif summary['needs_auth'] and not os.path.exists(va.FILES['openvpn_auth']):
            return jsonify({'error': 'This profile needs a user name and password - enter them below '
                                     'the profile.'}), 400

    va.write_private(va.FILES[kind], clean)
    if kind == 'openvpn':
        if user and pw:
            va.write_private(va.FILES['openvpn_auth'], f'{user}\n{pw}\n')
        elif not summary['needs_auth']:
            _remove(va.FILES['openvpn_auth'])
    st = va.load_state()[kind]
    _save_state(kind, enabled=True, rev=st['rev'] + 1)
    audit_log('vpn_configured', f'{LABELS[kind]} configuration saved')
    return jsonify({'status': 'saved', 'warnings': warnings, 'summary': va.summarize(kind)})


@vpn_bp.route('/api/vpn/<kind>/connect', methods=['POST'])
def vpn_connect(kind):
    if _bad_kind(kind):
        return jsonify({'error': 'Unknown VPN type'}), 404
    if va.summarize(kind) is None:
        return jsonify({'error': 'Paste a configuration first.'}), 400
    st = va.load_state()[kind]
    _save_state(kind, enabled=True, rev=st['rev'] + 1)   # new rev = retry now
    audit_log('vpn_connect', LABELS[kind])
    return jsonify({'status': 'connecting'})


@vpn_bp.route('/api/vpn/<kind>/disconnect', methods=['POST'])
def vpn_disconnect(kind):
    if _bad_kind(kind):
        return jsonify({'error': 'Unknown VPN type'}), 404
    _save_state(kind, enabled=False)
    audit_log('vpn_disconnect', LABELS[kind])
    return jsonify({'status': 'disconnected'})


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


@vpn_bp.route('/api/vpn/<kind>', methods=['DELETE'])
def vpn_delete(kind):
    if _bad_kind(kind):
        return jsonify({'error': 'Unknown VPN type'}), 404
    _save_state(kind, enabled=False)
    _remove(va.FILES[kind])
    if kind == 'openvpn':
        _remove(va.FILES['openvpn_auth'])
    audit_log('vpn_removed', f'{LABELS[kind]} configuration removed')
    return jsonify({'status': 'removed'})
