"""The source code of this version as a zip: make_source.py PROGRAM_FOLDER OUTPUT.zip

Everyone who can reach the web page may download it (app/api/source.py), so it only contains the
program: a fixed list of files and folders, and settings files without what was filled in.
"""
import io
import os
import re
import sys
import zipfile

_FOLDERS = ('app', 'shared', 'utils', 'web', 'docker', 'pi-image', 'scripts', 'licenses', 'Manuals')
_FILES = ('LICENSE', 'NOTICE.md', 'README.md', 'DOCKER.md', 'INSTALL-LINUX.md', 'FEATURE-MAP.md',
          'Dockerfile', 'Dockerfile.standalone', 'docker-compose.yml', 'docker-compose.standalone.yml',
          '.dockerignore', '.env.example', 'requirements.txt', 'mediaMTX.yml', 'main.py', 'vpn_agent.py', 'test_app.py',
          'install.sh', 'run-local.sh', 'run-local.ps1', 'setup.ps1', 'setup.bat', 'start.bat', 'tray.ps1', 'launch.vbs',
          'TAK Video Restreamer.bat', 'Stop TAK Video Restreamer.bat', 'configure-multicast.ps1',
          'build-pi-image.ps1', 'make-pi-package.ps1', 'make-windows-package.ps1')
_TYPES = ('.py', '.js', '.css', '.html', '.md', '.txt', '.png', '.ico', '.sh', '.service', '.yml', '.Dockerfile')
_SETTINGS = ('docker-compose.yml', 'docker-compose.standalone.yml', '.env.example', 'mediaMTX.yml')
def _clean(text):
    """A settings file without what was filled in on this machine."""
    text = re.sub(r'(?s)(# BEGIN MULTICAST PATHS\r?\n).*?[ \t]*# END MULTICAST PATHS', r'\1  # END MULTICAST PATHS', text)
    text = re.sub(r'(?im)^([^#\n]*(?:pass|password|passphrase|secret|secret_key|token)[ \t]*[:=][ \t]*)(?!changeme|replace-with)[^\s#][^\n]*$',
                  r'\1changeme', text)
    text = re.sub(r'(?m)^([ \t]+source:[ \t]*)(?!publisher)[a-z+]+://[^\n]*$', r'\1publisher', text)
    return re.sub(r'(://)[^/\s:@]+:[^/\s@]+@', r'\1', text)


def build(root):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        def add(rel):
            path = os.path.join(root, rel)
            if os.path.islink(path) or not os.path.isfile(path):
                return
            with open(path, 'rb') as f:
                data = f.read()
            if rel in _SETTINGS:
                data = _clean(data.decode('utf-8', 'replace')).encode('utf-8')
            z.writestr('TAK-Video-Restreamer/' + rel.replace(os.sep, '/'), data)

        for name in _FILES:
            add(name)
        for folder in _FOLDERS:
            for where, dirs, files in os.walk(os.path.join(root, folder)):
                dirs[:] = sorted(d for d in dirs if d != '__pycache__')
                for name in sorted(files):
                    if name.endswith(_TYPES) or (folder == 'docker' and '.' not in name):
                        add(os.path.relpath(os.path.join(where, name), root))
    return out.getvalue()


if __name__ == '__main__':
    with open(sys.argv[2], 'wb') as f:
        f.write(build(sys.argv[1]))
