@echo off
chcp 65001 >nul
rem Drag a Blu-ray backup folder onto this file, or run it and paste the path.
python "%~dp0bdsubinject.py" %*
echo.
pause
