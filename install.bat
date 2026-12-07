@echo off
setlocal
cd /d "%~dp0"
echo ============================================
echo   Inbox Manager - setup
echo ============================================

rem --- find Python -------------------------------------------------
set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY where py >nul 2>nul && set "PY=py"
if not defined PY (
    echo [ERROR] Python not found. Install Python 3.10+ from python.org
    echo         and tick "Add Python to PATH" during setup.
    pause
    exit /b 1
)
echo Using Python: %PY%

rem --- create virtual environment ----------------------------------
if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment in .venv ...
    %PY% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Could not create virtual environment.
        pause
        exit /b 1
    )
)

call ".venv\Scripts\activate.bat"

rem --- install dependencies ----------------------------------------
echo Upgrading pip ...
python -m pip install --upgrade pip
echo Installing core requirements ...
pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Dependency installation failed.
    pause
    exit /b 1
)
echo Installing GUI requirements (Flask) ...
pip install -r requirements-gui.txt
if errorlevel 1 (
    echo [WARN] GUI dependency install failed. The bot still works; GUI will not.
)

rem --- create config.json from the example -------------------------
if not exist "config.json" (
    copy "config.example.json" "config.json" >nul
    echo Created config.json - edit it: set bot_token and allowed_user_ids.
)

echo.
echo Done. Next:
echo   1) Edit config.json (Telegram token and your user id)
echo   2) Run start_gui.bat  or  start_bot.bat
echo.
pause
endlocal
