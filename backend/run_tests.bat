@echo off
set "PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Backend virtual environment not found: "%PYTHON%"
    exit /b 1
)
cd /d "%~dp0"
"%PYTHON%" -m pytest tests/ -v
