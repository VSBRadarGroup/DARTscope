@echo off
rem Double-click: sets up the LAN and USB for the DCA1000 (asks for administrator rights).
rem setup_dca1000.cmd -CheckOnly   only looks;   setup_dca1000.cmd -Revert   back to the settings from before
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_dca1000.ps1" %*
if "%~1"=="" pause
