@echo off
powershell -ExecutionPolicy Bypass -File "%~dp0start-gtm.ps1"
if errorlevel 1 pause
