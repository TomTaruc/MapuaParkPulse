@echo off
setlocal
cd /d "%~dp0"
if exist "C:\ppvision" set "PYTHONPATH=C:\ppvision;%PYTHONPATH%"
python cloud_gate_bridge.py
pause
