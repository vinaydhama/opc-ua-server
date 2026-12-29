@echo off
setlocal EnableExtensions EnableDelayedExpansion

cd /d "%~dp0"
set "COUNT=%~1"
if not defined COUNT (
    set /p "COUNT=How many OPC UA Simulator instances to launch? [default 2]: "
    if not defined COUNT set "COUNT=2"
)

set "BASE_OPC_PORT=4840"
set "BASE_WEB_PORT=8080"

echo ============================================================
echo   Launching %COUNT% OPC UA Simulator Instance(s)
echo ============================================================

for /L %%I in (1,1,%COUNT%) do (
    set /a "OFFSET=%%I-1"
    set /a "OPC_PORT=%BASE_OPC_PORT%+!OFFSET!"
    set /a "WEB_PORT=%BASE_WEB_PORT%+!OFFSET!"
    echo   [Instance %%I] OPC UA: opc.tcp://127.0.0.1:!OPC_PORT!/freeopcua/server/  ^|  Web UI: http://127.0.0.1:!WEB_PORT!
    start "OPC UA Simulator #%%I (UA:!OPC_PORT! Web:!WEB_PORT!)" cmd /k call "%~dp0start_server.bat" --endpoint opc.tcp://0.0.0.0:!OPC_PORT!/freeopcua/server/ --web-port !WEB_PORT! --server-name "OPC UA HMI Simulator #%%I" --log-dir logs\instance_%%I
)

echo.
echo All %COUNT% instance(s) started in separate windows.
echo Tip: In Instance #1 Settings (/settings), add Instance #2
echo      ^(opc.tcp://127.0.0.1:4841/freeopcua/server/^) as a Remote OPC UA Server
echo      to use remoteWrite / remoteRead steps in the Step Editor!
echo ============================================================
pause
