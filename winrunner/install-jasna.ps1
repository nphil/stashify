# Installs the Jasna decensor engine for the Stashify Windows runner.
#
# Downloads the frozen Jasna release (github.com/Kruk2/jasna, self-contained:
# bundled Python/TensorRT/ffmpeg/mkvmerge + model weights, ~3.4 GB in parts),
# extracts it, points the runner's config.json at jasna.exe, and restarts the
# runner task. Needs 7-Zip for the split .7z (uses an installed 7z.exe if
# found, else downloads the standalone 7zr.exe from 7-zip.org).
#
#   powershell -ExecutionPolicy Bypass -File install-jasna.ps1
#   ... -InstallDir "F:\Jasna"      # default: %LOCALAPPDATA%\StashifyRunner\jasna
#   ... -SkipDownload               # parts already in $InstallDir\parts
param(
    [string]$Version = "0.13.2",
    [string]$Root = "$env:LOCALAPPDATA\StashifyRunner",
    [string]$InstallDir = "",
    [switch]$SkipDownload
)
$ErrorActionPreference = "Stop"
if (-not $InstallDir) { $InstallDir = Join-Path $Root "jasna" }
$verNum = ($Version -replace '^v', '' -replace '-.*$', '')
$partsDir = Join-Path $InstallDir "parts"
$cfgPath = Join-Path $Root "config.json"

New-Item -ItemType Directory -Force $partsDir | Out-Null

# --- download the release parts (resumable via curl.exe, ships with Win10+) ---
# The part names and their count have changed three times across releases, so
# they come from the release itself: every Windows NVIDIA .7z part it lists.
if (-not $SkipDownload) {
    $assets = (Invoke-RestMethod "https://api.github.com/repos/Kruk2/jasna/releases/tags/v$Version").assets |
        Where-Object { $_.name -match '\.7z\.\d+$' -and $_.name -match 'win' -and $_.name -notmatch 'amd' } |
        Sort-Object name
    if (-not $assets) { throw "release v$Version lists no Windows NVIDIA .7z parts" }
    foreach ($a in $assets) {
        $dest = Join-Path $partsDir $a.name
        Write-Host "downloading $($a.name) ..." -ForegroundColor Cyan
        & curl.exe -L --fail --retry 3 -C - -o $dest $a.browser_download_url
        if ($LASTEXITCODE -ne 0) { throw "download failed: $($a.name)" }
        if ($a.digest -like "sha256:*" -and
            (Get-FileHash $dest -Algorithm SHA256).Hash -ne $a.digest.Substring(7)) {
            Remove-Item $dest -Force
            throw "checksum mismatch: $($a.name) (deleted - run again)"
        }
    }
}
# only this version's parts: an older download left in $partsDir must not be extracted instead
$parts = @(Get-ChildItem $partsDir -Filter "*$verNum*.7z.0*" | Sort-Object Name | ForEach-Object { $_.Name })
if (-not $parts) { $parts = @(Get-ChildItem $partsDir -Filter "*.7z.0*" | Sort-Object Name | ForEach-Object { $_.Name }) }
if (-not $parts) { throw "no .7z parts in $partsDir (use -SkipDownload only if parts are present)" }

# --- find or fetch a 7z extractor ---
$sevenZip = @("$env:ProgramFiles\7-Zip\7z.exe", "${env:ProgramFiles(x86)}\7-Zip\7z.exe") |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $sevenZip) {
    $sevenZip = Join-Path $partsDir "7zr.exe"
    if (-not (Test-Path $sevenZip)) {
        Write-Host "7-Zip not installed - fetching standalone 7zr.exe" -ForegroundColor Yellow
        & curl.exe -L --fail -o $sevenZip "https://7-zip.org/a/7zr.exe"
        if ($LASTEXITCODE -ne 0) { throw "could not fetch 7zr.exe" }
    }
}

# --- extract (first part implies the rest) ---
# Into a folder of its own, as the release notes ask for a full download: files of the
# previous version must not mix with the new ones (0.13 also needs NEW LTX models).
$extractDir = Join-Path $InstallDir "v$verNum"
New-Item -ItemType Directory -Force $extractDir | Out-Null
Write-Host "extracting to $extractDir ..." -ForegroundColor Cyan
& $sevenZip x -y "-o$extractDir" (Join-Path $partsDir $parts[0])
if ($LASTEXITCODE -ne 0) { throw "extraction failed" }

$exe = Get-ChildItem -Path $extractDir -Recurse -Filter "jasna*.exe" |
    Where-Object { $_.Name -match '^jasna(-cli)?\.exe$' } |
    Sort-Object { $_.Name -ne 'jasna-cli.exe' } | Select-Object -First 1
if (-not $exe) { throw "no jasna executable found under $extractDir after extraction" }
Write-Host "jasna executable: $($exe.FullName)" -ForegroundColor Green

# --- point the runner config at it (BOM-free write; PS5 Set-Content adds a BOM) ---
if (-not (Test-Path $cfgPath)) { throw "runner config not found at $cfgPath - run install.ps1 first" }
$cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json
$prevExe = $cfg.jasna_exe
$cfg | Add-Member -NotePropertyName jasna_exe -NotePropertyValue $exe.FullName -Force

# --- carry over the previous install's model_weights (release notes recommend it): optional
# models, TensorRT engines, compile caches and the LTX models (15-28 GB), so the first job does
# not prepare them again. Never over a file the new release ships. LTX files of another model
# release are safe to copy: the runner checks each against Hugging Face's size and sha256 before
# every LTX job and replaces any that do not match.
if ($prevExe -and (Test-Path $prevExe)) {
    $oldMw = Join-Path (Split-Path $prevExe -Parent) "model_weights"
    $newMw = Join-Path $exe.DirectoryName "model_weights"
    if ((Test-Path $oldMw) -and ($oldMw -ne $newMw)) {
        Write-Host "copying model_weights from the previous install ..." -ForegroundColor Cyan
        & robocopy.exe $oldMw $newMw /E /XC /XN /XO /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { Write-Warning "copying model_weights failed (robocopy $LASTEXITCODE); the first job prepares them again" }
        $global:LASTEXITCODE = 0
    }
}
# jasna >=0.8.0 dropped --working-directory (writes output in place); the runner
# must not pass it. (v0.8.0 also needs Nvidia driver >=610 on Windows.)
$inPlace = try { [version]$verNum -ge [version]"0.8.0" } catch { $true }
$cfg | Add-Member -NotePropertyName jasna_in_place -NotePropertyValue $inPlace -Force
$json = $cfg | ConvertTo-Json -Depth 8
[System.IO.File]::WriteAllText($cfgPath, $json, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "config.json: jasna_exe set (jasna_in_place=$inPlace)" -ForegroundColor Green

# --- restart the runner so /health advertises decensor ---
# (cmd /c swallows stderr: under EAP=Stop, PS 5.1 turns native stderr into a
# terminating error, and schtasks /End complains if the task isn't running)
cmd /c "schtasks /End /TN StashifyRunner >nul 2>&1"
Start-Sleep 2
cmd /c "schtasks /Run /TN StashifyRunner >nul 2>&1"
Start-Sleep 6
try {
    $h = Invoke-RestMethod "http://localhost:8712/ping" -TimeoutSec 5
    Write-Host ("runner ops now: " + ($h.ops -join ", ")) -ForegroundColor Green
    if ($h.ops -notcontains "decensor") { Write-Warning "runner is up but decensor not advertised - check jasna_exe in $cfgPath" }
} catch { Write-Warning "runner /ping not answering yet - check the tray icon" }

Write-Host ""
Write-Host "NOTE: the FIRST decensor job compiles TensorRT engines (15-60 min" -ForegroundColor Yellow
Write-Host "of silence before frames start; engines are cached after that)." -ForegroundColor Yellow
Write-Host "Cleanup: the downloaded parts in $partsDir can be deleted." -ForegroundColor DarkGray
