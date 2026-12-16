@echo off
rem Double-click to install all TAK Video Restreamer dependencies.
rem Extra arguments are passed through, e.g.:
rem   setup.bat -MulticastStreams "uas1=239.1.1.1:5000"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
echo.
pause
