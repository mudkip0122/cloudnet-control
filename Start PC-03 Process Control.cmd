@echo off
setlocal
cd /d "%~dp0"
set "CLOUDNET_CA=secrets\server.crt"
if not exist "%CLOUDNET_CA%" set "CLOUDNET_CA=server.crt"
set "CLOUDNET_TOKEN=secrets\agent-token.txt"
if not exist "%CLOUDNET_TOKEN%" set "CLOUDNET_TOKEN=secrets\token.txt"
if not exist ".venv\Scripts\python.exe" goto missing
if not exist "%CLOUDNET_CA%" goto missing
if not exist "%CLOUDNET_TOKEN%" goto missing
echo PC-03 only. Stop your old Agent with Ctrl+C before continuing.
echo Process inventory and protected termination will be enabled.
echo Remote exam control will be permitted. Exam mode starts OFF.
echo Actual power control lets the authenticated administrator shut down or reboot this PC.
echo Exam camera sharing is enabled for compatible servers.
echo Use the latest project source, including agent\window_inventory.py.
echo Exam policy: messengers, other browsers and AI apps need a displayed window.
echo Minimized and tray-only ordinary apps are excluded; remote tools are always checked.
echo Keep this PC's existing ID, certificate and token. Run in your logged-in desktop.
".venv\Scripts\python.exe" -m agent.main --host 13.238.97.144 --port 5000 --pc-id PC-03 --ca-file "%CLOUDNET_CA%" --token-file "%CLOUDNET_TOKEN%" --server-name 32.236.13.91 --live --enable-process-control --power-control execute --allow-remote-exam-control --watch-chrome-tabs --share-exam-camera
if /i "%~1"=="/background" exit /b %errorlevel%
echo Agent stopped. Review the messages above.
pause
exit /b
:missing
echo Missing Python environment, certificate, or this PC's Agent token.
echo Run this file from the CloudNet project folder with existing credentials.
if /i "%~1"=="/background" exit /b 1
pause
exit /b 1
