@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

echo ============================================
echo   Job Seeker - One-Command Setup ^& Launcher
echo ============================================
echo.

set "PY_EXE="

:: 1. Check existing python (>= 3.11)
where python >nul 2>nul
if %errorlevel%==0 (
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
    if !errorlevel!==0 set "PY_EXE=python"
)

if not defined PY_EXE (
    where py >nul 2>nul
    if !errorlevel!==0 (
        py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
        if !errorlevel!==0 set "PY_EXE=py -3"
    )
)

:: 2. Install Python 3.12 via winget if missing
if not defined PY_EXE (
    echo Python 3.11+ not found. Attempting automatic install via winget...
    where winget >nul 2>nul
    if !errorlevel!==0 (
        winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
        if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        if not defined PY_EXE if exist "%ProgramFiles%\Python312\python.exe" set "PY_EXE=%ProgramFiles%\Python312\python.exe"
    )
)

if not defined PY_EXE (
    echo.
    echo ERROR: Could not find or auto-install Python 3.11+.
    echo Please install Python 3.11+ from https://www.python.org/downloads/
    echo ^(Make sure to tick "Add Python to PATH"^) and run start.bat again.
    pause
    exit /b 1
)

:: 3. Create virtual environment if missing
if not exist "venv\Scripts\python.exe" (
    echo Creating virtual environment...
    %PY_EXE% -m venv venv
    if !errorlevel! neq 0 (
        echo ERROR: Failed to create virtual environment.
        pause
        exit /b 1
    )
)

:: 4. Install dependencies if any package is missing
venv\Scripts\python.exe -c "import fastapi, uvicorn, multipart, pymysql, pypdf, pymupdf, openpyxl, httpx, playwright" >nul 2>nul
if %errorlevel% neq 0 (
    echo Installing Python dependencies from requirements.txt...
    venv\Scripts\python.exe -m pip install --upgrade pip
    venv\Scripts\python.exe -m pip install -r requirements.txt
    if !errorlevel! neq 0 (
        echo ERROR: Failed to install dependencies.
        pause
        exit /b 1
    )
)

:: 4b. Remove unused compiled test binaries (greenlet ships *.pyd test extensions that Windows
::     Smart App Control may warn about; Job Seeker never loads them)
if exist "venv\Lib\site-packages\greenlet\tests\*.pyd" del /q "venv\Lib\site-packages\greenlet\tests\*.pyd" >nul 2>nul

:: 5. Install Playwright Chromium if missing
venv\Scripts\python.exe -c "import os; from playwright.sync_api import sync_playwright; p=sync_playwright().start(); ex=p.chromium.executable_path; p.stop(); raise SystemExit(0 if os.path.exists(ex) else 1)" >nul 2>nul
if %errorlevel% neq 0 (
    echo Downloading Chromium browser for Playwright...
    venv\Scripts\python.exe -m playwright install chromium
    if !errorlevel! neq 0 (
        echo ERROR: Failed to install Playwright Chromium.
        pause
        exit /b 1
    )
)

:: 6. Launch Job Seeker UI
echo.
echo Starting Job Seeker UI at http://127.0.0.1:8000 ...
echo Press Ctrl+C in this window to stop.
echo.
venv\Scripts\python.exe main.py ui --open
