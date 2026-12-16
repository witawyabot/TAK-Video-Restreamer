@echo off
rem Starts TAK Video Restreamer in the background (system-tray icon, no console window).
rem Prefer the "TAK Video Restreamer" shortcut, which does the same without a flash of this window.
rem Stop it from the tray icon (right-click > Stop and exit) or with "Stop TAK Video Restreamer.bat".
start "" wscript.exe "%~dp0launch.vbs" %*
