@echo off
cd /d "%~dp0"
if defined PYTHON_EXE (
    "%PYTHON_EXE%" server.py >> server.log 2>&1
) else if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" server.py >> server.log 2>&1
) else (
    python server.py >> server.log 2>&1
)
