@echo off
rem Called by the Windows launchers: "call python-win.cmd find" sets PY to a
rem Python 3.9+ if there is one; "call python-win.cmd install" downloads a
rem private copy (no admin rights, nothing written to the drive) and sets PY.
rem No setlocal on purpose: PY has to reach the caller.
set "LOCALPY=%LOCALAPPDATA%\LibraryPortal\python"
set "PY="
if /i "%~1"=="install" goto :install

:find
if exist "%LOCALPY%\python.exe" (
  "%LOCALPY%\python.exe" -c "import sys,sqlite3;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>&1 && set "PY="%LOCALPY%\python.exe""
)
if defined PY exit /b 0
for %%C in ("py -3" "python") do (
  if not defined PY ( %%~C -c "import sys,sqlite3;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>&1 && set "PY=%%~C" )
)
exit /b 0

:install
set "ARCH=amd64"
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "ARCH=arm64"
echo Downloading Python (about 11 MB, one time only)...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol='Tls12';" ^
  "$d=Join-Path $env:LOCALAPPDATA 'LibraryPortal\python'; if (Test-Path $d) { Remove-Item -Recurse -Force $d };" ^
  "New-Item -ItemType Directory -Force $d | Out-Null; $z=Join-Path $d 'python.zip';" ^
  "Invoke-WebRequest 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-%ARCH%.zip' -OutFile $z -UseBasicParsing;" ^
  "Expand-Archive $z $d -Force; Remove-Item $z;" ^
  "Get-ChildItem $d -Filter 'python*._pth' | Remove-Item"
rem The ._pth file is removed above: with it, the embedded Python ignores the
rem script's own folder, and the portal and servers could not import their
rem own modules.
goto :find
