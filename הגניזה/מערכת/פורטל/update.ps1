# Updater (Windows). Called by the update .bat with the folder to update:
#   powershell -File update.ps1 <folder>
# <folder> is a collection folder (holds a system folder with project.json)
# or the drive root beside several of them. Downloads the latest published
# code from GitHub and copies it over the code only: the data folder,
# databases (*.sqlite) and the user's notes (kept in %APPDATA%) are never
# touched - the published code does not contain them, and nothing outside the
# pure code folders is deleted.
# No Hebrew is written in this file on purpose: Hebrew folder names are found
# by their contents (project.json, hub.py), never spelled out.
param([Parameter(Mandatory = $true)][string]$Target)
$ErrorActionPreference = 'Stop'
$Repo = 'NatiRonen/library-portal'
$Port = 8780
$Title = 'Library portal update'

Add-Type -AssemblyName System.Windows.Forms
function Done($msg) { Write-Host ''; Write-Host $msg; [void][System.Windows.Forms.MessageBox]::Show($msg, $Title) }

# A collection folder's system folder: the subfolder holding project.json.
function SystemDir($folder) {
  Get-ChildItem -LiteralPath $folder -Directory -ErrorAction SilentlyContinue |
    Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'project.json') } |
    Select-Object -First 1
}
function ProjectId($sys) {
  $j = Get-Content -LiteralPath (Join-Path $sys.FullName 'project.json') -Raw -Encoding UTF8 | ConvertFrom-Json
  $j.id
}

try {
  $Target = $Target.TrimEnd('\')
  $isCollection = [bool](SystemDir $Target)
  $folders = @()
  if ($isCollection) { $folders = @(Get-Item -LiteralPath $Target) }
  else { $folders = @(Get-ChildItem -LiteralPath $Target -Directory | Where-Object { SystemDir $_.FullName }) }
  if ($folders.Count -eq 0) { Done 'No collection folders were found next to the update file.'; exit 1 }

  try {
    Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$Port/api/projects" | Out-Null
    Done 'The program is open. Close its window and run the update again.'; exit 1
  } catch { }

  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
  Write-Host 'Checking for a new version...'
  try {
    $stamp = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $remote = (Invoke-WebRequest -UseBasicParsing -TimeoutSec 20 "https://raw.githubusercontent.com/$Repo/main/VERSION?$stamp").Content.Trim()
  } catch { Done 'Could not reach the update server. Check the internet connection and try again.'; exit 1 }

  $outdated = $false
  foreach ($f in $folders) {
    $vf = Join-Path (SystemDir $f.FullName).FullName 'version.txt'
    $v = if (Test-Path -LiteralPath $vf) { (Get-Content -LiteralPath $vf -Raw).Trim() } else { '' }
    if ($v -ne $remote) { $outdated = $true }
  }
  if (-not $outdated) { Done "You already have the latest version ($remote)."; exit 0 }

  Write-Host "Downloading version $remote..."
  $tmp = Join-Path $env:TEMP ('portal-update-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Path $tmp | Out-Null
  try {
    $zip = Join-Path $tmp 'code.zip'
    try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 600 "https://github.com/$Repo/archive/refs/heads/main.zip" -OutFile $zip }
    catch { Done 'The download failed. Try again later.'; exit 1 }
    $x = Join-Path $tmp 'x'
    try { Expand-Archive -LiteralPath $zip -DestinationPath $x -Force }
    catch { New-Item -ItemType Directory -Path $x -Force | Out-Null; tar -xf $zip -C $x }
    $src = Get-ChildItem -LiteralPath $x -Directory | Select-Object -First 1
    if (-not $src -or -not (Test-Path -LiteralPath (Join-Path $src.FullName 'VERSION'))) { Done 'The update file is damaged. Try again.'; exit 1 }

    # robocopy: exit codes below 8 mean success. /XD skips Mac app bundles.
    function Copy-Tree($from, $to, [switch]$Mirror, [string[]]$Exclude = @()) {
      $a = @($from, $to, '/E', '/R:2', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS', '/NP', '/XF', '._*', '.DS_Store')
      if ($Mirror) { $a += '/MIR' }
      if ($Exclude.Count) { $a += '/XD'; $a += $Exclude }
      & robocopy @a | Out-Null
      if ($LASTEXITCODE -ge 8) { throw "copy failed: $from" }
    }

    $n = 0
    $srcFolders = Get-ChildItem -LiteralPath $src.FullName -Directory | Where-Object { SystemDir $_.FullName }
    foreach ($f in $folders) {
      $sys = SystemDir $f.FullName
      $id = ProjectId $sys
      $from = $srcFolders | Where-Object { (ProjectId (SystemDir $_.FullName)) -eq $id } | Select-Object -First 1
      if (-not $from) { Write-Host "Skipped $($f.Name) (not in the update)"; continue }
      Write-Host "Updating $($f.Name)..."
      $fromSys = SystemDir $from.FullName
      # The web folder is pure code: mirrored, so removed files go too.
      $web = Get-ChildItem -LiteralPath $fromSys.FullName -Directory |
        ForEach-Object { Join-Path $_.FullName 'web' } | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
      # Everything else is added or replaced, never deleted (the server folder holds databases).
      Copy-Tree $from.FullName $f.FullName -Exclude @('*.app', 'web')
      if ($web) {
        $rel = $web.Substring($from.FullName.Length)
        Copy-Tree $web ($f.FullName + $rel) -Mirror
      }
      $n++
    }
    # Run from the drive root: also its launchers and read-me.
    if (-not $isCollection) {
      Get-ChildItem -LiteralPath $src.FullName -File |
        Where-Object { $_.Name -ne 'VERSION' -and $_.Name -ne '.gitignore' -and $_.Name -notlike '._*' } |
        ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $Target -Force }
    }
    if ($n -eq 0) { Done 'Nothing was updated.'; exit 1 }
    Done "Update complete. Version: $remote"
  } finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
  }
} catch {
  Done ("The update failed: " + $_.Exception.Message)
  exit 1
}
