@echo off
setlocal EnableExtensions

if defined SIM_TITLE goto :set_custom_title
title OPC UA HMI Test Simulator
goto :title_done
:set_custom_title
title %SIM_TITLE%
:title_done

cd /d "%~dp0"

echo ============================================================
if defined SIM_TITLE echo   %SIM_TITLE%
if not defined SIM_TITLE echo   OPC UA / DA HMI Test Simulator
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
if defined SIM_CLIENT_URL echo   OPC UA Client  : %SIM_CLIENT_URL%
if defined SIM_CLIENT_URL echo                    ^(Security: None, Auth: Anonymous - do NOT use 0.0.0.0 in client^)
if defined SIM_WEB_PORT goto :show_web_urls
echo   Exact OPC UA bind, client, and web URLs are printed below once started.
goto :urls_done
:show_web_urls
echo   No-Code Editor : http://127.0.0.1:%SIM_WEB_PORT%
echo   Live Tags      : http://127.0.0.1:%SIM_WEB_PORT%/live-tags
echo   Traffic Log    : http://127.0.0.1:%SIM_WEB_PORT%/client-logs
echo   Settings ^& API : http://127.0.0.1:%SIM_WEB_PORT%/settings
echo   External API   : POST http://127.0.0.1:%SIM_WEB_PORT%/api/external/execute
:urls_done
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
