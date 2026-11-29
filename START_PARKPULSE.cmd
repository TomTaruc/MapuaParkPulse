@echo off
setlocal
cd /d "%~dp0"

rem Optional local vision dependencies for this development machine.
if exist "C:\ppvision" set "PYTHONPATH=C:\ppvision;%PYTHONPATH%"

echo Starting Mapua ParkPulse...
echo Open http://127.0.0.1:3000/gate and click "Start live camera".
echo Close this window to stop the server and any managed camera worker.
echo.

python server.py --host 127.0.0.1 --port 3000

if errorlevel 1 (
  echo.
  echo The server stopped with an error. Keep this window open for the message.
) else (
  echo.
  echo The server stopped normally.
)
pause
