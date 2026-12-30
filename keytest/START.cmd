@echo off
rem Keyboard test: no administrator, installs nothing. Hands off keyboard and mouse until it says DONE.
cd /d "%~dp0"
echo Hands off keyboard and mouse, about 5 to 10 minutes, until this window says DONE.
ping -n 4 127.0.0.1 >nul
set PYTHONUTF8=1
set PYTHONDONTWRITEBYTECODE=1
set PYTHONPATH=%~dp0kit;%~dp0kit\lib
kit\py\python.exe -s kit\runall.py
echo DONE. Next: VIEWER.cmd, see SHEET.txt.
pause
