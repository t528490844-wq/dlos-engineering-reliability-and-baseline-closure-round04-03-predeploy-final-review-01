@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -m jarvis.cli
if errorlevel 1 pause
