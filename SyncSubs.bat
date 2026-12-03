@echo off
chcp 65001 >nul
rem Subtitle sync only: drag a movie file onto this file, or run it and paste the paths.
python "%~dp0syncsubs.py" %*
echo.
pause
