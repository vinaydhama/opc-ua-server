@echo off
setlocal EnableExtensions

title OPC UA HMI Test Simulator
cd /d "%~dp0"

echo ============================================================
echo   OPC UA / DA HMI Test Simulator
echo ============================================================

set "PORTABLE_PYTHON=%~dp0runtime\python\python.exe"
set "VENV_DIR=%~dp0.venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"
set "WHEELHOUSE=%~dp0wheelhouse"
set "OFFLINE_REQ=%~dp0requirements-offline.txt"
set "RUN_PYTHON="

if exist "%PORTABLE_PYTHON%" (
    echo [INFO] Using bundled offline Python runtime ^(portable mode^).
    set "RUN_PYTHON=%PORTABLE_PYTHON%"
    goto :launch
)

if exist "%VENV_PYTHON%" (
    echo [INFO] Using local virtual environment ^(.venv^).
    set "RUN_PYTHON=%VENV_PYTHON%"
    goto :launch
)

echo [INFO] No bundled runtime or .venv found. Setting up .venv...
where py >nul 2>&1
if %errorlevel%==0 (
    py -3 -m venv "%VENV_DIR%"
) else (
    where python >nul 2>&1
    if %errorlevel%==0 (
        python -m venv "%VENV_DIR%"
    ) else (
        echo [ERROR] Python 3 was not found on PATH and runtime\python is missing.
        echo Please run install_offline.bat or install Python 3.11-3.13.
        pause
        exit /b 1
    )
)
if errorlevel 1 (
    echo [ERROR] Failed to create virtual environment.
    pause
    exit /b 1
)

if exist "%WHEELHOUSE%" (
    echo [INFO] Installing packages OFFLINE from wheelhouse\...
    if exist "%OFFLINE_REQ%" (
        "%VENV_PYTHON%" -m pip install --no-index --find-links="%WHEELHOUSE%" -r "%OFFLINE_REQ%"
    ) else (
        "%VENV_PYTHON%" -m pip install --no-index --find-links="%WHEELHOUSE%" -r requirements.txt
    )
) else (
    echo [INFO] Installing dependencies from requirements.txt...
    "%VENV_PYTHON%" -m pip install --upgrade pip >nul 2>&1
    "%VENV_PYTHON%" -m pip install -r requirements.txt
)
if errorlevel 1 (
    echo [ERROR] Failed to install Python packages.
    pause
    exit /b 1
)
set "RUN_PYTHON=%VENV_PYTHON%"

:launch
echo.
echo [INFO] Starting simulator server...
echo   OPC UA Client  : opc.tcp://127.0.0.1:4840/freeopcua/server/
echo                    ^(Security: None, Auth: Anonymous - do NOT use 0.0.0.0 in client^)
echo   No-Code Editor : http://127.0.0.1:8080
echo   Live Tags      : http://127.0.0.1:8080/live-tags
echo   Traffic Log    : http://127.0.0.1:8080/client-logs
echo   Settings ^& API : http://127.0.0.1:8080/settings
echo   External API   : POST http://127.0.0.1:8080/api/external/execute
echo.
echo   Press Ctrl+C to stop the server.
echo ============================================================
echo.

"%RUN_PYTHON%" server.py %*
set "EXIT_CODE=%errorlevel%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Server exited with code %EXIT_CODE%.
    pause
)

exit /b %EXIT_CODE%
