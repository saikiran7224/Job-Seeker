#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "============================================"
echo "  Job Seeker - One-Command Setup & Launcher"
echo "============================================"
echo ""

PY_EXE=""

# 1. Check existing Python (>= 3.11)
for cmd in python3 python; do
    if command -v "$cmd" >/dev/null 2>&1; then
        if "$cmd" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
            PY_EXE="$cmd"
            break
        fi
    fi
done

# 2. Install Python 3.12 via apt if missing on Debian/Ubuntu
if [ -z "$PY_EXE" ]; then
    echo "Python 3.11+ not found. Checking for apt..."
    if command -v apt-get >/dev/null 2>&1; then
        sudo apt-get update
        sudo apt-get install -y python3.12 python3.12-venv python3-pip
        if command -v python3.12 >/dev/null 2>&1; then
            PY_EXE="python3.12"
        elif command -v python3 >/dev/null 2>&1; then
            PY_EXE="python3"
        fi
    fi
fi

if [ -z "$PY_EXE" ]; then
    echo ""
    echo "ERROR: Could not find or auto-install Python 3.11+."
    echo "Please install Python 3.11+ and python3-venv using your Linux package manager,"
    echo "then run ./start.sh again."
    exit 1
fi

# 3. Create virtual environment if missing
if [ ! -x "venv/bin/python" ]; then
    echo "Creating virtual environment..."
    "$PY_EXE" -m venv venv
fi

# 4. Install dependencies if any package is missing
if ! venv/bin/python -c "import fastapi, uvicorn, multipart, pymysql, pypdf, pymupdf, openpyxl, httpx, playwright" >/dev/null 2>&1; then
    echo "Installing Python dependencies from requirements.txt..."
    venv/bin/python -m pip install --upgrade pip
    venv/bin/python -m pip install -r requirements.txt
fi

# 5. Install Playwright Chromium if missing
if ! venv/bin/python -c "import os; from playwright.sync_api import sync_playwright; p=sync_playwright().start(); ex=p.chromium.executable_path; p.stop(); raise SystemExit(0 if os.path.exists(ex) else 1)" >/dev/null 2>&1; then
    echo "Downloading Chromium browser for Playwright..."
    venv/bin/python -m playwright install chromium
fi

# 6. Launch Job Seeker UI
echo ""
echo "Starting Job Seeker UI at http://127.0.0.1:8000 ..."
echo "Press Ctrl+C in this terminal to stop."
echo ""
exec venv/bin/python main.py ui --open
