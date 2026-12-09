@echo off
setlocal EnableExtensions
rem Start - double-click to open this collection in the browser.
rem Closing this window stops it. Runs the setup by itself the first time.
rem No Hebrew is written in this file on purpose (see the setup file).
chcp 65001 >nul
rem Python writes UTF-8 whatever the system's code page (an English Windows
rem has no Hebrew in it, and a Hebrew path printed through a pipe stopped
rem the program).
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
set "ID=genizah"
set "PORT=8780"
set "URL=http://127.0.0.1:%PORT%/p/%ID%/"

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
rem Hebrew folder names in Explorer (a hidden desktop.ini per folder, nothing
rem renamed; see folder-names.ps1). In the background: the start is not held up.
if exist "%PORTAL%\folder-names.ps1" start "" /b powershell -NoProfile -ExecutionPolicy Bypass -File "%PORTAL%\folder-names.ps1" "%~dp0." >nul 2>&1

call "%PORTAL%\python-win.cmd" find
if defined PY goto :python
rem Already open, but no Python here to show a window with: the browser.
curl -s -o nul --max-time 2 "http://127.0.0.1:%PORT%/api/projects" >nul 2>&1 && (
  start "" "%URL%"
  exit /b 0
)
echo First run on this computer - installing Python...
call "%PORTAL%\python-win.cmd" install
if not defined PY (
  echo.
  echo Python could not be set up. Check the internet connection and try again.
  pause
  exit /b 1
)
echo Installing the window library...
%PY% "%PORTAL%\desktop.py" --install-gui
:python
rem Already open, from this folder or another one: desktop.py sees that and
rem only opens a window showing this collection.

echo Opening... the first start can take up to a minute.
echo The program opens in its own window. Closing that window stops it.
echo.
rem Its own window (pywebview, or Edge as an app window); exit code 3 means
rem neither is available, and the browser is used as before.
%PY% "%PORTAL%\desktop.py" --port %PORT% --start %ID% --open-project %ID%
if not errorlevel 1 exit /b 0
if errorlevel 3 if not errorlevel 4 %PY% "%PORTAL%\hub.py" --port %PORT% --start %ID% --open-project %ID% --open
echo.
echo The program stopped.
pause
exit /b 1
