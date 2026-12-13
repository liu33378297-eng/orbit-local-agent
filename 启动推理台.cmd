@echo off
cd /d "%~dp0"
python manager.py
if errorlevel 1 pause
