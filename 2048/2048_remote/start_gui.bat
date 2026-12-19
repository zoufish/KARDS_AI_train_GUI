@echo off
rem 2048+DQN GUI launcher (no console window).
rem Prefers a Python that has tkinter + CUDA; falls back to system Python.
cd /d "%~dp0"

set "VENV=D:\desktop\2048\.venv"
set "VENVPY=%VENV%\Scripts\python.exe"
set "VENVPYW=%VENV%\Scripts\pythonw.exe"

if exist "%VENVPY%" (
    "%VENVPY%" -c "import tkinter" >nul 2>nul
    if not errorlevel 1 (
        echo [info] launching with GPU env: %VENV%
        start "" "%VENVPYW%" "%~dp0main_gui.py"
        goto :eof
    )
)

where pythonw >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found. Please install Python 3.8+ with tkinter.
    pause
    exit /b 1
)
echo [info] launching with system Python (CPU if no CUDA)
start "" pythonw "%~dp0main_gui.py"
