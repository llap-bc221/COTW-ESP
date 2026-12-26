@echo off
setlocal
cd /d "%~dp0"

for %%F in ("%~dp0COTW-ESP*.exe") do (
    start "" "%%~fF"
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

echo 未找到发布版程序，且无法运行 main.py。请安装 Python 3.10+ 和 Pillow。
pause
endlocal
