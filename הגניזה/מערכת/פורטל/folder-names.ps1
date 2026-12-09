# Hebrew folder names in Windows Explorer (Windows only). Called by the
# Windows launchers and by update.ps1 with a collection folder or the drive
# root beside several of them:
#   powershell -File folder-names.ps1 <folder>
# Explorer shows a folder under the name in its desktop.ini
# (LocalizedResourceName), so the data folders read in Hebrew while their real
# names - which the servers, the catalogues and every stored path use - stay
# as they are. Only a hidden desktop.ini is added to each folder; nothing is
# renamed, moved or deleted.
# The names come from each collection's system folder: folder-names.json
#   "names":   { "<path under the data folder>": "<display name>" }  ('*' matches one level)
#   "holders": { "file": "holders.json", "folders": ["pdf/*/*", ...] }
#              holder folders (named by harvest.py's _safe() of the English
#              name) take the Hebrew name from that catalogue file.
# A folder that already has a desktop.ini is left alone, so this is cheap to
# run on every start, and any name changed by hand is kept.
# No Hebrew is written in this file on purpose: the names live in the JSON.
param([Parameter(Mandatory = $true)][string]$Target)
$ErrorActionPreference = 'Stop'

function SystemDir($folder) {
  # -Force: the system folder is hidden.
  Get-ChildItem -LiteralPath $folder -Directory -Force -ErrorAction SilentlyContinue |
    Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'project.json') } |
    Select-Object -First 1
}
function Read-Json($path) {
  Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
}

# Folders under $base matching a/b/c ('*' or '?' in a level is a pattern).
# Literal levels are joined, not globbed: library names hold [ and ].
function Expand-Folders($base, $pattern) {
  $cur = @($base)
  foreach ($seg in ($pattern -split '[\\/]')) {
    $next = @()
    foreach ($d in $cur) {
      if ($seg -match '[*?]') {
        $next += @([IO.Directory]::GetDirectories($d) | Where-Object { [IO.Path]::GetFileName($_) -like $seg })
      } else {
        $p = [IO.Path]::Combine($d, $seg)
        if ([IO.Directory]::Exists($p)) { $next += $p }
      }
    }
    $cur = $next
    if ($cur.Count -eq 0) { break }
  }
  $cur
}

$script:added = 0
function Set-DisplayName($dir, $name) {
  $ini = [IO.Path]::Combine($dir, 'desktop.ini')
  if (-not $name -or [IO.File]::Exists($ini)) { return }
  # UTF-16 with a BOM: the encoding Explorer reads Unicode names from.
  [IO.File]::WriteAllText($ini, "[.ShellClassInfo]`r`nLocalizedResourceName=$name`r`n", [Text.Encoding]::Unicode)
  [IO.File]::SetAttributes($ini, [IO.FileAttributes]::Hidden -bor [IO.FileAttributes]::System)
  # Explorer reads desktop.ini only in a read-only (or system) folder; on a
  # folder the flag does not stop files being added or removed.
  $a = [IO.File]::GetAttributes($dir)
  [IO.File]::SetAttributes($dir, $a -bor [IO.FileAttributes]::ReadOnly)
  $script:added++
}

# harvest.py's _safe(), then reduced to letters and digits (accents folded):
# Python and .NET disagree on combining accents, so both sides are compared
# in this reduced form.
function Key($s) {
  $s = [regex]::Replace([string]$s, '[^\w\u0590-\u05FF.\-]+', '_').Trim('.', '_')
  if ($s.Length -gt 120) { $s = $s.Substring(0, 120) }
  $s = $s.Normalize([Text.NormalizationForm]::FormKD).ToLowerInvariant()
  [regex]::Replace($s, '[^a-z0-9\u0590-\u05FF]', '')
}

try {
  $Target = [IO.Path]::GetFullPath($Target).TrimEnd('\')
  if (SystemDir $Target) { $folders = @(Get-Item -LiteralPath $Target) }
  else { $folders = @(Get-ChildItem -LiteralPath $Target -Directory | Where-Object { SystemDir $_.FullName }) }

  foreach ($f in $folders) {
    try {
      $sys = (SystemDir $f.FullName).FullName
      $cfgFile = Join-Path $sys 'folder-names.json'
      if (-not (Test-Path -LiteralPath $cfgFile)) { continue }
      $cfg = Read-Json $cfgFile
      $proj = Read-Json (Join-Path $sys 'project.json')
      $data = $null
      foreach ($d in @($proj.data)) {
        $p = [IO.Path]::GetFullPath([IO.Path]::Combine($sys, $d))
        if ([IO.Directory]::Exists($p)) { $data = $p; break }
      }
      if (-not $data) { continue }

      if ($cfg.names) {
        foreach ($e in $cfg.names.PSObject.Properties) {
          foreach ($dir in (Expand-Folders $data $e.Name)) { Set-DisplayName $dir $e.Value }
        }
      }
      if ($cfg.holders) {
        $hf = [IO.Path]::Combine($data, $cfg.holders.file)
        if ([IO.File]::Exists($hf)) {
          $he = @{}
          # PowerShell 5 hands a JSON array over as one object: assigned
          # first, foreach then walks its items.
          $list = Read-Json $hf
          foreach ($h in $list) {
            $en = if ($h.en) { $h.en } else { $h.name }
            if ($h.name -match '[\u0590-\u05FF]') {
              $k = Key $en
              if ($k -and -not $he.ContainsKey($k)) { $he[$k] = $h.name }
            }
          }
          foreach ($pat in @($cfg.holders.folders)) {
            foreach ($dir in (Expand-Folders $data $pat)) {
              $k = Key ([IO.Path]::GetFileName($dir))
              if ($k -and $he.ContainsKey($k)) { Set-DisplayName $dir $he[$k] }
            }
          }
        }
      }
    } catch {
      Write-Host "Folder names skipped for $($f.Name): $($_.Exception.Message)"
    }
  }
  if ($script:added) { Write-Host "Folder names added: $script:added" }
} catch {
  Write-Host "Folder names skipped: $($_.Exception.Message)"
}
