@echo off
setlocal EnableExtensions
rem Setup - first time on each computer. Gets what the program needs (Python)
rem and checks that everything is in place. Safe to run again at any time.
rem No Hebrew is written in this file on purpose: cmd reads batch files in the
rem console code page, so folder names are found, not typed.
chcp 65001 >nul
cd /d "%~dp0"

set "PORTAL="
rem The system folder is hidden, and "for /d" skips hidden folders: they are
rem listed with "dir /a:d" instead.
for /f "delims=" %%D in ('dir /b /a:d "%~dp0" 2^>nul') do if exist "%~dp0%%D\project.json" for /d %%P in ("%~dp0%%D\*") do if exist "%%~P\hub.py" set "PORTAL=%%~P"
if not defined PORTAL (
  echo The system folder was not found next to this file.
  echo Keep this file inside the collection folder.
  pause
  exit /b 1
)

echo Setup
echo =====
echo.
echo 1. Python
call "%PORTAL%\python-win.cmd" find
if defined PY (
  echo    Already installed.
) else (
  echo    Not found - installing a private copy. This needs the internet once.
  call "%PORTAL%\python-win.cmd" install
)
if not defined PY (
  echo.
  echo    Setup failed. Check the internet connection and run this file again,
  echo    or install Python from https://www.python.org/downloads/
  pause
  exit /b 1
)

echo.
echo 2. Checking the program
%PY% "%PORTAL%\hub.py" --help >nul 2>&1
if errorlevel 1 (
  echo    The check failed - files may be missing from the system folder.
  pause
  exit /b 1
)
echo    OK.
echo.
echo Setup is complete. From now on, open the collection with the start file.
pause
