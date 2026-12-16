@echo off
rem Starts TAK Video Restreamer in the background (system-tray icon).
rem Feeds, multicast addresses and network interfaces are set in the web page: Settings > Video Feeds.
rem To run it in this console window instead (for troubleshooting), use: start.bat console
if /i "%~1"=="console" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run-local.ps1"
    pause
    exit /b
)
start "" wscript.exe "%~dp0launch.vbs"
