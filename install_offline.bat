@echo off
setlocal EnableExtensions EnableDelayedExpansion

title OPC UA HMI Test Simulator - Offline Installer
cd /d "%~dp0"

set "SOURCE_DIR=%~dp0"
if "%SOURCE_DIR:~-1%"=="\" set "SOURCE_DIR=%SOURCE_DIR:~0,-1%"

set "MODE="
set "TARGET_DIR="
set "DO_SHORTCUT=0"
set "DO_FIREWALL=0"
set "SILENT=0"

:parse_args
if "%~1"=="" goto :args_done
if /I "%~1"=="/portable" ( set "MODE=1" & shift & goto :parse_args )
if /I "%~1"=="/venv"     ( set "MODE=2" & shift & goto :parse_args )
if /I "%~1"=="/shortcut" ( set "DO_SHORTCUT=1" & shift & goto :parse_args )
if /I "%~1"=="/firewall" ( set "DO_FIREWALL=1" & shift & goto :parse_args )
if /I "%~1"=="/silent"   ( set "SILENT=1" & shift & goto :parse_args )
if /I "%~1"=="/dir"      ( set "TARGET_DIR=%~2" & shift & shift & goto :parse_args )
shift
goto :parse_args

:args_done
echo ============================================================
echo   OPC UA / DA HMI Test Simulator - Offline Installer
echo ============================================================
echo.
echo Source folder: "%SOURCE_DIR%"
echo.

if not exist "%SOURCE_DIR%\runtime\python\python.exe" if not exist "%SOURCE_DIR%\wheelhouse" (
    echo [ERROR] This folder does not contain offline packages ^(runtime\python\ or wheelhouse\^).
    echo.
    echo You appear to be running install_offline.bat from a git clone ^(main branch^).
    echo Download and extract one of the offline bundles instead:
    echo   Full portable ^(Python 3.12 + packages^):
    echo     https://github.com/vinaydhama/opc-ua-server/raw/offline-release/opc-ua-server-offline-win-x64.zip
    echo   Wheels-only ^(requires Python 3.11-3.13^):
    echo     https://github.com/vinaydhama/opc-ua-server/raw/offline-release/opc-ua-server-offline-wheels-win-x64.zip
    echo.
    echo Or build one on an online PC by running: python build_offline_bundle.py
    echo.
    if "%SILENT%"=="0" pause
    exit /b 1
)

if not defined MODE (
    if exist "%SOURCE_DIR%\runtime\python\python.exe" (
        echo Choose installation mode:
        echo   [1] Portable Offline Setup ^(uses bundled Python 3.12 + preinstalled packages^)
        echo       Recommended - NO internet, NO Python pre-install, NO admin required.
        echo   [2] Virtual Environment Offline Setup ^(.venv^)
        echo       Uses existing system Python 3.11-3.13 + installs wheels from wheelhouse\.
        echo.
        set /p "MODE=Enter choice [1 or 2, default 1]: "
        if not defined MODE set "MODE=1"
    ) else (
        echo [INFO] Bundled runtime\python not included; using Offline Virtual Environment mode ^(.venv + wheelhouse\^).
        set "MODE=2"
    )
)

if not defined TARGET_DIR (
    if "%SILENT%"=="1" (
        set "TARGET_DIR=%SOURCE_DIR%"
    ) else (
        echo.
        echo Leave blank to configure in-place at "%SOURCE_DIR%"
        set /p "TARGET_DIR=Install directory - e.g. C:\Tools\opc-ua-server: "
        if not defined TARGET_DIR set "TARGET_DIR=%SOURCE_DIR%"
    )
)
if "%TARGET_DIR:~-1%"=="\" set "TARGET_DIR=%TARGET_DIR:~0,-1%"

if /I not "%TARGET_DIR%"=="%SOURCE_DIR%" (
    echo.
    echo [INFO] Copying files to "%TARGET_DIR%"...
    if not exist "%TARGET_DIR%" mkdir "%TARGET_DIR%"
    robocopy "%SOURCE_DIR%" "%TARGET_DIR%" /E /NFL /NDL /NJH /NJS /NC /NS /XD ".venv" "logs" >nul
    if errorlevel 8 (
        echo [ERROR] Failed to copy files to "%TARGET_DIR%".
        if "%SILENT%"=="0" pause
        exit /b 1
    )
)

cd /d "%TARGET_DIR%"
if not exist "%TARGET_DIR%\logs" mkdir "%TARGET_DIR%\logs"

if "%MODE%"=="2" goto :install_venv

:install_portable
if not exist "%TARGET_DIR%\runtime\python\python.exe" (
    echo [ERROR] Bundled runtime\python\python.exe not found!
    echo Re-extract the full offline zip or choose mode [2] ^(venv^).
    if "%SILENT%"=="0" pause
    exit /b 1
)
set "VERIFY_PY=%TARGET_DIR%\runtime\python\python.exe"
goto :verify

:install_venv
echo.
echo [INFO] Looking for installed Python 3.11-3.13...
set "SYS_PY="
where py >nul 2>&1
if %errorlevel%==0 (
    set "SYS_PY=py -3"
) else (
    where python >nul 2>&1
    if %errorlevel%==0 set "SYS_PY=python"
)
if not defined SYS_PY (
    echo [ERROR] Python 3 was not found on PATH.
    echo Please choose mode [1] ^(Portable^) to use the bundled Python 3.12 runtime.
    if "%SILENT%"=="0" pause
    exit /b 1
)

echo [INFO] Creating virtual environment at "%TARGET_DIR%\.venv"...
%SYS_PY% -m venv "%TARGET_DIR%\.venv"
if errorlevel 1 (
    echo [ERROR] Failed to create virtual environment.
    if "%SILENT%"=="0" pause
    exit /b 1
)

if not exist "%TARGET_DIR%\wheelhouse" (
    echo [ERROR] wheelhouse\ folder not found in "%TARGET_DIR%".
    if "%SILENT%"=="0" pause
    exit /b 1
)

echo [INFO] Installing Python packages strictly OFFLINE from wheelhouse\...
"%TARGET_DIR%\.venv\Scripts\python.exe" -m pip install --no-index --find-links="%TARGET_DIR%\wheelhouse" -r "%TARGET_DIR%\requirements-offline.txt"
if errorlevel 1 (
    echo [ERROR] Offline pip install failed.
    echo Ensure your Python version is 3.11, 3.12, or 3.13 (64-bit Windows).
    if "%SILENT%"=="0" pause
    exit /b 1
)
set "VERIFY_PY=%TARGET_DIR%\.venv\Scripts\python.exe"

:verify
echo.
echo [INFO] Verifying offline installation...
"%VERIFY_PY%" -c "import sys, asyncua, cryptography, cffi, aiosqlite, anyio, dateutil, pytz, sortedcontainers, simulator; print('  Python :', sys.version.split()[0]); print('  asyncua:', asyncua.__version__); print('  crypto :', cryptography.__version__); print('  OK     : All required modules loaded offline!')"
if errorlevel 1 (
    echo [ERROR] Verification failed! Check error output above.
    if "%SILENT%"=="0" pause
    exit /b 1
)

if "%SILENT%"=="0" if "%DO_SHORTCUT%"=="0" (
    echo.
    set /p "ANS_SC=Create Desktop shortcut? [Y/n]: "
    if /I "!ANS_SC!"=="" set "DO_SHORTCUT=1"
    if /I "!ANS_SC!"=="Y" set "DO_SHORTCUT=1"
)
if "%DO_SHORTCUT%"=="1" (
    echo [INFO] Creating Desktop shortcut...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut([Environment]::GetFolderPath('Desktop') + '\OPC UA HMI Simulator.lnk'); $sc.TargetPath = '%TARGET_DIR%\start_server.bat'; $sc.WorkingDirectory = '%TARGET_DIR%'; $sc.Description = 'OPC UA / DA HMI Test Simulator'; $sc.Save()"
)

if "%SILENT%"=="0" if "%DO_FIREWALL%"=="0" (
    echo.
    set /p "ANS_FW=Add Windows Firewall rule for inbound TCP port 4840 [requires Admin]? [y/N]: "
    if /I "!ANS_FW!"=="Y" set "DO_FIREWALL=1"
)
if "%DO_FIREWALL%"=="1" (
    echo [INFO] Adding firewall rule for TCP port 4840...
    netsh advfirewall firewall add rule name="OPC UA HMI Simulator (TCP 4840)" dir=in action=allow protocol=TCP localport=4840 >nul 2>&1
    if errorlevel 1 (
        echo [WARN] Could not add firewall rule. Right-click install_offline.bat and "Run as administrator" if remote PCs need to connect.
    ) else (
        echo [OK] Firewall rule added for inbound TCP port 4840.
    )
)

echo.
echo ============================================================
echo   Installation Complete!
echo ============================================================
echo   Install Folder : %TARGET_DIR%
echo   Launch Server  : %TARGET_DIR%\start_server.bat
echo   OPC UA Client  : opc.tcp://127.0.0.1:4840/freeopcua/server/
echo                    ^(Security: None, Auth: Anonymous^)
echo   Web Editor     : http://127.0.0.1:8080
echo   Live Tags      : http://127.0.0.1:8080/live-tags
echo   Settings ^& API : http://127.0.0.1:8080/settings
echo ============================================================
echo.

if "%SILENT%"=="0" pause
exit /b 0
