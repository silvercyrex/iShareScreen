@echo off
rem The viewer hears nothing from the Mac for 15 seconds, as if the network were gone. Nothing else is touched.
cd /d "%~dp0"
if not exist kit\py\python.exe echo The kit folder is gone. & pause & exit /b 1
type nul>kit\break
echo Network "off" for 15 seconds. Look at the viewer's window, do not type into it.
ping -n 16 127.0.0.1 >nul
del kit\break
echo Network "on" again.
ping -n 6 127.0.0.1 >nul
