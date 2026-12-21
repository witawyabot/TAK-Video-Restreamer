"""
Checks for feed names and file names that arrive from outside.

Both end up in file paths, video addresses and FFmpeg commands, so every web
request with such a name is checked here first (see create_app).
"""
import os
import re

# The characters MediaMTX accepts in a path name
_FEED_RE = re.compile(r'[A-Za-z0-9_./-]{1,128}')


def valid_feed_name(name) -> bool:
    """True for 'drone1' and 'site/drone1'; False for '../x', '/x', 'x/', 'a//b', 'x?y'."""
    return (isinstance(name, str) and _FEED_RE.fullmatch(name) is not None
            and all(part not in ('', '.', '..') for part in name.split('/')))



_PLAIN_RE = re.compile(r'[A-Za-z0-9_.-]{1,64}')


def plain_name(name, dots=True) -> bool:
    """A name without folders: letters, numbers, - and _ (and . unless dots=False), at most 64."""
    return isinstance(name, str) and _PLAIN_RE.fullmatch(name) is not None and (dots or '.' not in name)


def valid_file_name(name) -> bool:
    """A plain file name: no folders, drive letters or control characters."""
    return (isinstance(name, str) and 0 < len(name) <= 255 and name not in ('.', '..')
            and '..' not in name and not re.search(r'[\x00-\x1f/\\:]', name))


def inside(path, folder) -> bool:
    """True if `path` is below `folder` (and not the folder itself), after following links."""
    folder = os.path.realpath(folder)
    path = os.path.realpath(path)
    try:
        return path != folder and os.path.commonpath([path, folder]) == folder
    except ValueError:          # another drive
        return False


def redact(text) -> str:
    """Hide passwords in an address, or in any text with addresses in it (FFmpeg messages)."""
    text = re.sub(r'(://[^/\s:@]*:)[^/\s]*@', r'\1***@', str(text))
    return re.sub(r'(?i)(passphrase=)[^&\s]+', r'\1***', text)
