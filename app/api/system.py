"""
Stop the whole restreamer from the web UI (Windows desktop install).

POST /api/system/stop runs `tray.ps1 -Stop`, the same thing the tray's
"Stop and exit" item and "Stop TAK Video Restreamer.bat" do: it ends the tray,
the web server, MediaMTX and any FFmpeg jobs started from this folder.

The stopper is started through WMI (Win32_Process.Create) rather than as a
child of this server, because `tray.ps1 -Stop` kills the server's whole process
tree, and a child would be killed along with it before finishing.
"""
from flask import Blueprint, jsonify
import logging
import os
import platform
import subprocess
import threading
import time

from app.auth import audit_log

logger = logging.getLogger(__name__)

system_bp = Blueprint('system', __name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TRAY = os.path.join(_ROOT, 'tray.ps1')


def _launch_stopper():
    time.sleep(0.7)  # let the HTTP response reach the browser first
    stop_cmd = (f'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden '
                f'-File "{_TRAY}" -Stop')
    ps = ("Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
          f"-Arguments @{{ CommandLine = '{stop_cmd.replace(chr(39), chr(39) * 2)}' }} | Out-Null")
    try:
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps],
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                       timeout=30, check=False)
    except Exception:
        logger.exception('Could not start the stop script')


def _can_stop():
    return platform.system() == 'Windows' and os.path.isfile(_TRAY)


@system_bp.route('/api/system/info', methods=['GET'])
def system_info():
    """What this install can do from the web page (the Docker install has no Stop button)."""
    from app.api.vpn import vpn_available
    return jsonify({'can_stop': _can_stop(),
                    'vpn': vpn_available(),
                    'platform': 'windows' if platform.system() == 'Windows' else 'linux',
                    'docker': os.path.exists('/.dockerenv')})


@system_bp.route('/api/system/stop', methods=['POST'])
def stop_app():
    if not _can_stop():
        return jsonify({'error': 'Stopping from the web page is only available on the Windows desktop install. '
                                 'Stop the container or service instead.'}), 501
    audit_log('app_stopped', 'Stopped from the web UI')
    logger.info('Stop requested from the web UI')
    threading.Thread(target=_launch_stopper, daemon=True).start()
    return jsonify({'status': 'stopping'})
