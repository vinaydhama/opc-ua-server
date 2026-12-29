@echo off
setlocal EnableExtensions

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

set "COUNT=%~1"
if not defined COUNT (
    set /p "COUNT=How many OPC UA Simulator instances to launch? [default 2]: "
    if not defined COUNT set "COUNT=2"
)

set "BASE_OPC_PORT=4840"
set "BASE_WEB_PORT=8080"

echo ============================================================
echo   Launching %COUNT% OPC UA Simulator Instance^(s^)
echo ============================================================

for /L %%I in (1,1,%COUNT%) do call :launch_one %%I

echo.
echo All %COUNT% instance^(s^) started in separate windows.
echo Tip: In Instance #1 Settings ^(/settings^), add Instance #2
echo      ^(opc.tcp://127.0.0.1:4841/freeopcua/server/^) as a Remote OPC UA Server
echo      to use remoteWrite / remoteRead steps in the Step Editor!
echo ============================================================
pause
exit /b 0

:launch_one
setlocal EnableExtensions
set "IDX=%~1"
set /a "OFFSET=%IDX%-1"
set /a "OPC_PORT=%BASE_OPC_PORT%+%OFFSET%"
set /a "WEB_PORT=%BASE_WEB_PORT%+%OFFSET%"
set "SIM_TITLE=OPC UA Simulator #%IDX% (UA:%OPC_PORT% Web:%WEB_PORT%)"
set "SIM_CLIENT_URL=opc.tcp://127.0.0.1:%OPC_PORT%/freeopcua/server/"
set "SIM_WEB_PORT=%WEB_PORT%"
echo   [Instance %IDX%] OPC UA: %SIM_CLIENT_URL%  ^|  Web UI: http://127.0.0.1:%WEB_PORT%
start "%SIM_TITLE%" cmd /k call "%SCRIPT_DIR%start_server.bat" --endpoint opc.tcp://0.0.0.0:%OPC_PORT%/freeopcua/server/ --web-port %WEB_PORT% --server-name "OPC UA HMI Simulator #%IDX%" --log-dir logs\instance_%IDX%
endlocal
exit /b 0
