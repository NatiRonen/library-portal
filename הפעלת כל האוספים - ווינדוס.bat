@echo off
setlocal EnableExtensions
rem Open all collections - the home screen showing every collection folder
rem next to this file. Closing this window stops the program.
rem No Hebrew is written in this file on purpose (see the setup file).
chcp 65001 >nul
rem Python writes UTF-8 whatever the system's code page (an English Windows
rem has no Hebrew in it, and a Hebrew path printed through a pipe stopped
rem the program).
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "PORT=8780"
set "URL=http://127.0.0.1:%PORT%/"

set "PORTAL="
rem The system folder is hidden, and "for /d" skips hidden folders: they are
rem listed with "dir /a:d" instead.
for /d %%C in ("%~dp0*") do for /f "delims=" %%D in ('dir /b /a:d "%%~C" 2^>nul') do if exist "%%~C\%%D\project.json" for /d %%P in ("%%~C\%%D\*") do if exist "%%~P\hub.py" if not defined PORTAL set "PORTAL=%%~P"
if not defined PORTAL (
  echo No collection folders were found next to this file.
  pause
  exit /b 1
)
rem Hebrew folder names in Explorer, for every collection here (a hidden
rem desktop.ini per folder, nothing renamed; see folder-names.ps1).
if exist "%PORTAL%\folder-names.ps1" start "" /b powershell -NoProfile -ExecutionPolicy Bypass -File "%PORTAL%\folder-names.ps1" "%~dp0." >nul 2>&1

call "%PORTAL%\python-win.cmd" find
if defined PY goto :python
rem Already open, but no Python here to show a window with: the browser.
curl -s -o nul --max-time 2 "%URL%api/projects" >nul 2>&1 && (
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
rem Already open: desktop.py sees that and only opens a window showing it.

echo Opening all collections... the first start can take up to a minute.
echo The program opens in its own window. Closing that window stops it.
echo.
rem Its own window (pywebview, or Edge as an app window); exit code 3 means
rem neither is available, and the browser is used as before.
%PY% "%PORTAL%\desktop.py" --port %PORT% --root "%ROOT%"
if not errorlevel 1 exit /b 0
if errorlevel 3 if not errorlevel 4 %PY% "%PORTAL%\hub.py" --port %PORT% --root "%ROOT%" --open
echo.
echo The program stopped.
pause
exit /b 1
