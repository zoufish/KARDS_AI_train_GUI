@echo off
rem 2048+DQN launcher (with console, for debugging).
cd /d "%~dp0"

set "VENV=D:\desktop\2048\.venv"
set "VENVPY=%VENV%\Scripts\python.exe"

if exist "%VENVPY%" (
    "%VENVPY%" -c "import tkinter" >nul 2>nul
    if not errorlevel 1 (
        echo [info] launching with GPU env: %VENV%
        "%VENVPY%" "%~dp0main.py"
        goto :eof
    )
)

echo [info] launching with system Python (CPU if no CUDA)
python "%~dp0main.py"
