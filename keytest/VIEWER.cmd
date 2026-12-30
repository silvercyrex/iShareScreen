@echo off
rem The Windows client against the lab Mac, for a person. Installs nothing. Another Mac: VIEWER.cmd ADDRESS USER
cd /d "%~dp0"
if not exist kit\py\python.exe echo The kit folder is gone. & pause & exit /b 1
if not exist result md result
set MAC=%1
if "%MAC%"=="" set MAC=10.168.13.118
set WHO=%2
if "%WHO%"=="" set WHO=rstest
set PYTHONUTF8=1
set PYTHONDONTWRITEBYTECODE=1
set PYTHONPATH=%~dp0kit\view;%~dp0kit\lib
echo Leave this window open. The password window comes in a few seconds.
kit\py\python.exe -s -m isharescreen.cli --frontend desktop --host %MAC% -u %WHO% --auth nonsrp --share-without-asking --ask-password --connection-name "Lab Mac" 2>>result\viewer.log
echo Ended with code %ERRORLEVEL%.
echo Ended with code %ERRORLEVEL%.>>result\viewer.log
pause
