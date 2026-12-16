# Other software used

| Software | License | Source code |
| --- | --- | --- |
| [FFmpeg](https://ffmpeg.org) | GPL version 3 or later, [GPL-3.0.txt](GPL-3.0.txt) | see below |
| [MediaMTX](https://github.com/bluenviron/mediamtx) v1.19.2 | MIT, [MediaMTX-MIT.txt](MediaMTX-MIT.txt) | https://github.com/bluenviron/mediamtx/tree/v1.19.2 |
| [hls.js](https://github.com/video-dev/hls.js) 1.5.17 (`web/static/hls.min.js`), Copyright (c) 2017 Dailymotion | Apache 2.0, [Apache-2.0.txt](Apache-2.0.txt) | https://github.com/video-dev/hls.js/tree/v1.5.17 |
| [Socket.IO](https://socket.io) 4.7.5 (`web/static/socket.io.min.js`), (c) 2014-2024 Guillermo Rauch | MIT, [Socket.IO-MIT.txt](Socket.IO-MIT.txt) | https://github.com/socketio/socket.io |
| Python, OpenSSL and the Python packages | their own licenses, in their folders in the Windows download | https://www.python.org, https://www.openssl.org, https://pypi.org |

## FFmpeg

FFmpeg is a separate program that the restreamer starts. It is not changed.

- **Windows download** (`ffmpeg-local`): build `N-128915-g3d16b774d7-20261115` by BtbN, with libx264, libx265
  and other libraries built in. FFmpeg's source is commit `3d16b774d7` of https://github.com/FFmpeg/FFmpeg.
  The scripts that fetch and build it with all its libraries are at https://github.com/BtbN/FFmpeg-Builds.
- **Docker and Raspberry Pi**: the package from Debian. Its source is at https://packages.debian.org/source/bookworm/ffmpeg.

If one of these sources is no longer available, ask for it where you got this program.
