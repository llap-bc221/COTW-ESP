@echo off
setlocal
cd /d "%~dp0"

if exist "%~dp0COTW-ESP.exe" (
    start "" "%~dp0COTW-ESP.exe"
    exit /b 0
)

if exist "%~dp0COTW ESP.exe" (
    start "" "%~dp0COTW ESP.exe"
    exit /b 0
)

chcp 65001 >nul
set PYTHONUTF8=1

where py >nul 2>nul
if not errorlevel 1 (
    py -3 main.py
    if not errorlevel 1 exit /b 0
)

where python >nul 2>nul
if not errorlevel 1 (
    python main.py
    if not errorlevel 1 exit /b 0
)

echo COTW-ESP.exe was not found. Run it directly, or install Python 3.10+ with Pillow to run main.py.
pause
endlocal
