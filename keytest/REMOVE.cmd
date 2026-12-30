@echo off
rem Removes the programs of this kit. The result folder and the sheet stay.
cd /d "%~dp0"
rd /s /q "%~dp0kit"
if exist "%~dp0kit" (echo NOT fully removed: close the viewer, then start this once more.) else (echo Removed. Left: result and these small files.)
pause
