"""Source code of the running version, as the GNU Affero General Public License asks (section 13)."""
import os
import sys
import threading

from flask import Blueprint, Response

source_bp = Blueprint('source', __name__)

_APP = os.path.realpath(os.path.join(os.path.dirname(__file__), '..', '..'))
_lock = threading.Lock()
_zip = None


def _load():
    ready = os.path.join(_APP, 'source.zip')    # made while the Docker image was built
    if os.path.isfile(ready):
        with open(ready, 'rb') as f:
            return f.read()
    sys.path.insert(0, os.path.join(_APP, 'utils'))
    try:
        from make_source import build
    finally:
        sys.path.pop(0)
    return build(_APP)


@source_bp.route('/source', methods=['GET'])
def source():
    """Open to everyone who can reach the web page; see utils/make_source.py for what is in it."""
    global _zip
    with _lock:
        if _zip is None:
            _zip = _load()
    return Response(_zip, mimetype='application/zip', headers={
        'Content-Disposition': 'attachment; filename="TAK-Video-Restreamer-source.zip"'})
