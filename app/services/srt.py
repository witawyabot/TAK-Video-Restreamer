"""
SRT encryption. When it is switched on in Settings, MediaMTX only accepts SRT senders
and viewers that use the passphrase - also this program's own connections.

Saved in DATA_DIR/srt_settings.json ("encryption": true, "passphrase": "..."). The start
scripts put it in the MediaMTX configuration (utils/mediamtx_runtime.py); apply() changes
a running MediaMTX.
"""
from app.config import DATA_DIR, MEDIAMTX_API_URL
from utils.mediamtx_runtime import srt_passphrase


def key_param():
    """'&passphrase=...' for this program's own srt:// addresses, or ''."""
    p = srt_passphrase(DATA_DIR)
    return f'&passphrase={p}' if p else ''


def apply():
    """Give the saved passphrase (or none) to the running MediaMTX. True when it worked."""
    from app.services.mediamtx import MediaMTXClient
    p = srt_passphrase(DATA_DIR)
    return MediaMTXClient(MEDIAMTX_API_URL).patch_path_defaults(
        {'srtPublishPassphrase': p, 'srtReadPassphrase': p})
