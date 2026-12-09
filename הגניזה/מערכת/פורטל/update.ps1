# Updater (Windows). Called by the update .bat with the folder to update:
#   powershell -File update.ps1 <folder>
# <folder> is a collection folder (holds a system folder with project.json)
# or the drive root beside several of them. Shows the installed version and
# the published ones (newest first and preselected), downloads the chosen one
# from GitHub and copies it over the code only - going back to an older
# version works the same way: the data folder,
# databases (*.sqlite) and the user's notes (kept on the drive, beside the collection folders) are never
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
  # -Force: the system folder is hidden.
  Get-ChildItem -LiteralPath $folder -Directory -Force -ErrorAction SilentlyContinue |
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
  # Text from GitHub is UTF-8 (version notes may be in Hebrew); PowerShell 5
  # would decode it as Latin-1, so the bytes are decoded here.
  function Get-Text($url) {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 20 $url
    [Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray())
  }
  $raw = "https://raw.githubusercontent.com/$Repo/main"
  $stamp = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  Write-Host 'Checking which versions exist...'
  try { $latest = (Get-Text "$raw/VERSION?$stamp").Trim() }
  catch { Done 'Could not reach the update server. Check the internet connection and try again.'; exit 1 }
  # ConvertFrom-Json in PowerShell 5 returns a JSON array as one object; assigning
  # it first and then wrapping with @() gives one item per version.
  try { $versions = (Get-Text "$raw/versions.json?$stamp") | ConvertFrom-Json; $versions = @($versions) }
  catch { $versions = @() }
  if ($versions.Count -eq 0) { $versions = @([pscustomobject]@{ version = $latest; note = '' }) }

  # Installed: the folders' common version, or nothing if they differ.
  $cur = $null
  foreach ($f in $folders) {
    $vf = Join-Path (SystemDir $f.FullName).FullName 'version.txt'
    $v = if (Test-Path -LiteralPath $vf) { (Get-Content -LiteralPath $vf -Raw).Trim() } else { '' }
    if ($null -eq $cur) { $cur = $v } elseif ($cur -ne $v) { $cur = '' }
  }

  # The version list: newest first and preselected, Enter installs it.
  $form = New-Object Windows.Forms.Form
  $form.Text = $Title; $form.Width = 560; $form.Height = 400
  $form.StartPosition = 'CenterScreen'; $form.FormBorderStyle = 'FixedDialog'
  $form.MaximizeBox = $false; $form.MinimizeBox = $false; $form.TopMost = $true
  $lbl = New-Object Windows.Forms.Label
  $lbl.Left = 12; $lbl.Top = 10; $lbl.Width = 520; $lbl.Height = 48
  $state = if ($cur -eq $versions[0].version) { 'You have the newest version.' } else { 'A new version is available.' }
  $lbl.Text = "Installed version: $(if ($cur) { $cur } else { 'unknown' })`n$state  Choose the version to install:"
  $list = New-Object Windows.Forms.ListBox
  $list.Left = 12; $list.Top = 62; $list.Width = 520; $list.Height = 250
  for ($i = 0; $i -lt $versions.Count; $i++) {
    $v = $versions[$i]; $t = $v.version
    if ($i -eq 0) { $t += '  (newest)' }
    if ($v.version -eq $cur) { $t += '  (installed)' }
    if ($v.note) { $t += '  -  ' + $v.note }
    [void]$list.Items.Add($t)
  }
  $list.SelectedIndex = 0
  $ok = New-Object Windows.Forms.Button
  $ok.Text = 'Install'; $ok.Left = 352; $ok.Top = 322; $ok.Width = 85; $ok.DialogResult = 'OK'
  $cancel = New-Object Windows.Forms.Button
  $cancel.Text = 'Cancel'; $cancel.Left = 447; $cancel.Top = 322; $cancel.Width = 85; $cancel.DialogResult = 'Cancel'
  $form.AcceptButton = $ok; $form.CancelButton = $cancel
  $list.Add_DoubleClick({ $form.DialogResult = 'OK'; $form.Close() })
  $form.Controls.AddRange(@($lbl, $list, $ok, $cancel))
  if ($form.ShowDialog() -ne 'OK' -or $list.SelectedIndex -lt 0) { Write-Host 'Cancelled.'; exit 0 }
  $want = $versions[$list.SelectedIndex].version
  if ($want -eq $cur) { Done "Version $want is already installed."; exit 0 }

  Write-Host "Downloading version $want..."
  $tmp = Join-Path $env:TEMP ('portal-update-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Path $tmp | Out-Null
  try {
    $zip = Join-Path $tmp 'code.zip'
    try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 600 "https://github.com/$Repo/archive/refs/tags/v$want.zip" -OutFile $zip }
    catch {
      try {
        if ($want -ne $latest) { throw 'no such version' }
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 600 "https://github.com/$Repo/archive/refs/heads/main.zip" -OutFile $zip
      } catch { Done 'The download failed. Try again later.'; exit 1 }
    }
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
      # robocopy copies folder attributes: hide the system folder again, so
      # it is not deleted or moved by accident.
      $s = Get-Item -LiteralPath $sys.FullName -Force
      $s.Attributes = $s.Attributes -bor [IO.FileAttributes]::Hidden
      # Hebrew folder names in Explorer, by the code just installed. Its own
      # process: whatever happens there, the update itself has succeeded.
      $fn = Get-ChildItem -LiteralPath $sys.FullName -Directory |
        ForEach-Object { Join-Path $_.FullName 'folder-names.ps1' } | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
      if ($fn) { try { & powershell -NoProfile -ExecutionPolicy Bypass -File $fn $f.FullName } catch { } }
      $n++
    }
    # Run from the drive root: also its launchers and read-me.
    if (-not $isCollection) {
      Get-ChildItem -LiteralPath $src.FullName -File |
        Where-Object { $_.Name -ne 'VERSION' -and $_.Name -ne 'versions.json' -and $_.Name -ne '.gitignore' -and $_.Name -notlike '._*' } |
        ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $Target -Force }
    }
    if ($n -eq 0) { Done 'Nothing was updated.'; exit 1 }
    Done "Update complete. Installed version: $want"
  } finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
  }
} catch {
  Done ("The update failed: " + $_.Exception.Message)
  exit 1
}
