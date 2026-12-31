@echo off
title Kellex Minecraft - close this window to stop the manager
cd /d "%~dp0"
color 0A

echo ============================================
echo   Kellex Minecraft
echo ============================================
echo.

:: Check Python
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo ERROR: Python not found.
    echo Download from: https://www.python.org/downloads/
    echo Make sure to check "Add Python to PATH" during install.
    echo.
    pause
    exit /b 1
)

echo Python found. Checking dependencies...

:: Install Flask (used by manager and by the updater)
python -m pip install flask --quiet --no-warn-script-location 2>nul
if %errorlevel% neq 0 (
    echo Installing Flask...
    python -m pip install flask
    if %errorlevel% neq 0 (
        echo.
        echo ERROR: Could not install Flask.
        echo Try running this manually:  python -m pip install flask
        echo.
        pause
        exit /b 1
    )
)

:: Optional: CPU and memory graphs. Everything else works without it.
python -m pip install "psutil>=5.9.0" --quiet --no-warn-script-location 2>nul

:: Optional: passkeys for signing in. Everything else works without it.
python -m pip install "webauthn>=3.1,<4" --quiet --no-warn-script-location 2>nul

:: Read the previously-known install path. The updater module stores
:: it in %APPDATA%\KellexServerManager\install_path.txt
set "INSTALL_RECORD=%APPDATA%\KellexServerManager\install_path.txt"
set "CURRENT_DIR=%~dp0"
:: Strip trailing backslash from CURRENT_DIR for clean comparison
if "%CURRENT_DIR:~-1%"=="\" set "CURRENT_DIR=%CURRENT_DIR:~0,-1%"

if not exist "%INSTALL_RECORD%" goto :first_run

:: Read the previous install path
set "PREV_DIR="
for /f "usebackq delims=" %%i in ("%INSTALL_RECORD%") do set "PREV_DIR=%%i"

:: Strip trailing backslash if present
if defined PREV_DIR if "%PREV_DIR:~-1%"=="\" set "PREV_DIR=%PREV_DIR:~0,-1%"

:: If the recorded path doesn't exist anymore, treat as fresh install
if not exist "%PREV_DIR%\core.py" goto :first_run

:: Compare normalized paths (case-insensitive on Windows)
if /i "%PREV_DIR%"=="%CURRENT_DIR%" goto :normal_launch

:: Different folder than last time -- check for a running manager BEFORE
:: invoking the updater. If Kellex is already running we want to tell the
:: user clearly in this terminal window rather than have them confused
:: about why the updater is showing an error.
echo.
echo Checking whether Kellex is already running...
python -c "import socket;s=socket.socket();s.settimeout(0.5);exit(0 if s.connect_ex(('127.0.0.1',8765))==0 else 1)" >nul 2>&1
if %errorlevel% equ 0 (
    echo.
    echo ============================================
    echo   Kellex is already running
    echo ============================================
    echo.
    echo Something is listening on port 8765 -- that's the existing Kellex
    echo manager. Updating files while the manager is running could leave
    echo it in an inconsistent state.
    echo.
    echo Close the existing Kellex window first (its title says
    echo "close this window to stop the manager"), then run START.bat again.
    echo.
    pause
    exit /b 1
)

:: Hand off to the updater
echo.
echo ============================================
echo   Detected a possible update
echo ============================================
echo.
echo This folder:      %CURRENT_DIR%
echo Previous install: %PREV_DIR%
echo.
echo Opening updater in your browser...
echo.

python kellex_updater.py "%CURRENT_DIR%" "%PREV_DIR%"
set "UPDATER_RC=%errorlevel%"

if "%UPDATER_RC%"=="0" (
    echo.
    echo Update complete. Launching Kellex from %PREV_DIR%...
    echo.
    cd /d "%PREV_DIR%"
    goto :normal_launch
)
if "%UPDATER_RC%"=="1" (
    echo.
    echo Running as a separate install from %CURRENT_DIR%...
    echo.
    goto :normal_launch
)
if "%UPDATER_RC%"=="2" (
    echo.
    echo Cancelled. Exiting.
    pause
    exit /b 0
)
echo.
echo Updater reported an error (code %UPDATER_RC%). Launching manager anyway...
echo.
goto :normal_launch

:first_run
:: Either truly first run, or the recorded path went stale. Record the
:: current directory as the known install path.
if not exist "%APPDATA%\KellexServerManager" mkdir "%APPDATA%\KellexServerManager"
echo %CURRENT_DIR%> "%INSTALL_RECORD%"

:normal_launch
echo Dependencies OK. Launching manager...
echo.
python server_manager.py
