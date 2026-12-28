@echo off
setlocal EnableExtensions

title OPC UA HMI Test Simulator
cd /d "%~dp0"

echo ============================================================
echo   OPC UA / DA HMI Test Simulator
echo ============================================================

set "VENV_DIR=%~dp0.venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"

if not exist "%VENV_PYTHON%" (
    echo [INFO] Virtual environment not found. Creating .venv...
    where py >nul 2>&1
    if %errorlevel%==0 (
        py -3 -m venv "%VENV_DIR%"
    ) else (
        where python >nul 2>&1
        if %errorlevel%==0 (
            python -m venv "%VENV_DIR%"
        ) else (
            echo [ERROR] Python 3 was not found on PATH.
            echo Please install Python 3.10+ from https://www.python.org/downloads/
            echo and make sure "Add python.exe to PATH" is checked.
            pause
            exit /b 1
        )
    )
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )

    echo [INFO] Installing dependencies from requirements.txt...
    "%VENV_PYTHON%" -m pip install --upgrade pip >nul 2>&1
    "%VENV_PYTHON%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install Python packages from requirements.txt.
        pause
        exit /b 1
    )
)

echo.
echo [INFO] Starting simulator server...
echo   No-Code Editor : http://127.0.0.1:8080
echo   Live Tags      : http://127.0.0.1:8080/live-tags
echo   Settings ^& API : http://127.0.0.1:8080/settings
echo   External API   : POST http://127.0.0.1:8080/api/external/execute
echo.
echo   Press Ctrl+C to stop the server.
echo ============================================================
echo.

"%VENV_PYTHON%" server.py %*
set "EXIT_CODE=%errorlevel%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Server exited with code %EXIT_CODE%.
    pause
)

exit /b %EXIT_CODE%
