@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Virtual environment not found. Run install.bat first.
    pause
    exit /b 1
)
echo Starting web GUI at http://127.0.0.1:8765  (press Ctrl+C to stop)
".venv\Scripts\python.exe" gui.py
pause
