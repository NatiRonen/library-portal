@echo off
setlocal EnableExtensions
rem Update - double-click to download the latest version of the program.
rem Only the program files are replaced; the data and your notes are kept.
rem No Hebrew is written in this file on purpose (see the setup file).
chcp 65001 >nul
cd /d "%~dp0"
set "TARGET=%~dp0"
if "%TARGET:~-1%"=="\" set "TARGET=%TARGET:~0,-1%"

set "UPD="
rem The system folder is hidden, and "for /d" skips hidden folders: they are
rem listed with "dir /a:d" instead.
for /f "delims=" %%D in ('dir /b /a:d "%~dp0" 2^>nul') do if exist "%~dp0%%D\project.json" for /d %%P in ("%~dp0%%D\*") do if exist "%%~P\update.ps1" if not defined UPD set "UPD=%%~P\update.ps1"
for /d %%C in ("%~dp0*") do for /f "delims=" %%D in ('dir /b /a:d "%%~C" 2^>nul') do if exist "%%~C\%%D\project.json" for /d %%P in ("%%~C\%%D\*") do if exist "%%~P\update.ps1" if not defined UPD set "UPD=%%~P\update.ps1"
if not defined UPD (
  echo The system folder was not found next to this file.
  pause
  exit /b 1
)
rem Run a copy: the original is replaced during the update. The last line is
rem read whole before it runs, so replacing this file mid-way is harmless.
copy /y "%UPD%" "%TEMP%\portal-update.ps1" >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%TEMP%\portal-update.ps1" "%TARGET%" & pause & exit /b
