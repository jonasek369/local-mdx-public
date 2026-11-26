@echo off
REM Run from the folder containing this script so it works from any directory
cd /d "%~dp0"
SET VENV_DIR=venv

IF NOT EXIST "%VENV_DIR%\Scripts\python.exe" (
    echo Creating virtual environment...
    python -m venv "%VENV_DIR%"
)

"%VENV_DIR%\Scripts\python.exe" -m pip install -r requirements.txt

"%VENV_DIR%\Scripts\python.exe" -m rewrite.frontend.server