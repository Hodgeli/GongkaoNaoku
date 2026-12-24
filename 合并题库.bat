@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY="
where python >nul 2>nul && set "PY=python"
if defined PY goto :havepy
where py >nul 2>nul && set "PY=py"
if defined PY goto :havepy
echo [ERROR] Python not found. Install Python 3.8+ and make sure it is in PATH.
pause
exit /b 1

:havepy
echo [INFO] Assembling kaogong.db from kaogong.db.part-* ...
"%PY%" assemble_db.py
if errorlevel 1 (echo [ERROR] Assemble failed. & pause & exit /b 1)
echo [OK] Done. You can now run 启动考公系统.bat
pause
