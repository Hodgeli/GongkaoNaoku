@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUNBUFFERED=1"

set "PY="
where python >nul 2>nul && set "PY=python"
if defined PY goto :havepy
where py >nul 2>nul && set "PY=py"
if defined PY goto :havepy
echo [ERROR] Python not found. Install Python 3.8+ and make sure it is in PATH.
pause
exit /b 1

:havepy
echo [INFO] Using Python: %PY%

if exist kaogong.db goto :run
echo [INFO] First run: assembling question bank, please wait...
"%PY%" assemble_db.py
if errorlevel 1 goto :impfail

:run
echo [INFO] Starting local server at  http://127.0.0.1:8300
echo [INFO] Browser will open automatically. Keep this window OPEN; closing it stops the server.
start "" "http://127.0.0.1:8300"
"%PY%" server.py
echo.
echo [INFO] Server has stopped.
pause
exit /b 0

:impfail
echo [ERROR] Failed to assemble question bank. Check Python and kaogong.db.part-* files.
pause
exit /b 1
