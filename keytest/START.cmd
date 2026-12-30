@echo off
rem Keyboard test: no administrator, installs nothing. Hands off keyboard and mouse until it says DONE.
cd /d "%~dp0"
echo Hands off keyboard and mouse, about 5 to 10 minutes, until this window says DONE.
ping -n 4 127.0.0.1 >nul
set PYTHONUTF8=1
set PYTHONDONTWRITEBYTECODE=1
set PYTHONPATH=%~dp0kit;%~dp0kit\lib
kit\py\python.exe -s kit\runall.py
ping -n 4 127.0.0.1 >nul
rd /s /q "%~dp0kit"
set MSG=removed: the kit folder with Python, the test code, its browser profiles and temporary files. Left: START.cmd and result.
if exist "%~dp0kit" set MSG=NOT fully removed, please delete by hand: the kit folder
echo %MSG%
echo %MSG%>>"%~dp0result\result.txt"
echo DONE
pause
