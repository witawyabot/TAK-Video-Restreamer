@echo off
rem Stops the background TAK Video Restreamer started by "TAK Video Restreamer.bat".
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0tray.ps1" -Stop
