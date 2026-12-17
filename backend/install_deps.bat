@echo off
set "PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Backend virtual environment not found: "%PYTHON%"
    exit /b 1
)
"%PYTHON%" -m pip install pytest-asyncio aiosqlite sqlalchemy[asyncio] pydantic pydantic-settings fastapi httpx
