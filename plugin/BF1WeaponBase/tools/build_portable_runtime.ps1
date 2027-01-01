<#
.SYNOPSIS
    Build a self-contained portable Python 3.12.10 runtime under tools\_py_embed
    with pre-installed C-accelerated lz4 (zero system Python or pip required).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\plugin\BF1WeaponBase\tools\build_portable_runtime.ps1
#>
param(
    [string]$OutDir = "",
    [string]$PythonVersion = "3.12.10",
    [switch]$Force
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$ToolsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $OutDir) {
    $OutDir = Join-Path $ToolsDir "_py_embed"
}
$PyExe = Join-Path $OutDir "python.exe"

if ((Test-Path $PyExe) -and (-not $Force)) {
    & $PyExe -c "import sys, lz4.block" *> $null
    if ($LASTEXITCODE -eq 0) {
        Write-Host "[OK] Portable runtime with lz4 already ready: $OutDir"
        exit 0
    }
}

$pyZip = Join-Path $env:TEMP ("bf1_py_embed_" + ($PythonVersion -replace '\.', '') + ".zip")
$pyUrls = @(
    "https://mirrors.huaweicloud.com/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip",
    "https://npmmirror.com/mirrors/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip",
    "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"
)

$ok = $false
foreach ($u in $pyUrls) {
    try {
        Write-Host "[INFO] Downloading portable Python $PythonVersion : $u"
        Invoke-WebRequest -Uri $u -OutFile $pyZip -UseBasicParsing -TimeoutSec 60
        $ok = $true
        break
    } catch {
        Write-Host "[WARN] Download failed ($u): $($_.Exception.Message)"
    }
}
if (-not $ok) {
    throw "Failed to download portable Python $PythonVersion from all mirrors."
}

if (Test-Path $OutDir) {
    Remove-Item $OutDir -Recurse -Force
}
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
Expand-Archive -Path $pyZip -DestinationPath $OutDir -Force
Remove-Item $pyZip -Force -ErrorAction SilentlyContinue

# Configure python3XX._pth so embedded Python sees Lib\site-packages and parent tools dir
$pthFile = Get-ChildItem -Path $OutDir -Filter "python*._pth" | Select-Object -First 1
if ($pthFile) {
    $lines = Get-Content $pthFile.FullName
    $out = @()
    foreach ($l in $lines) {
        if ($l -match '^#\s*import site') { $out += 'import site' } else { $out += $l }
    }
    if ($out -notcontains 'Lib\site-packages') { $out += 'Lib\site-packages' }
    if ($out -notcontains '..') { $out += '..' }
    Set-Content -Path $pthFile.FullName -Value $out -Encoding ASCII
}

# Install C-accelerated lz4 wheel directly (no pip required; wheel is a standard zip)
$siteDir = Join-Path $OutDir "Lib\site-packages"
New-Item -ItemType Directory -Path $siteDir -Force | Out-Null
$pyTag = "cp" + (($PythonVersion.Split('.')[0..1]) -join "")
$whlUrl = $null
foreach ($metaUrl in @(
    "https://pypi.tuna.tsinghua.edu.cn/pypi/lz4/json",
    "https://pypi.org/pypi/lz4/json"
)) {
    try {
        $meta = Invoke-RestMethod -Uri $metaUrl -UseBasicParsing -TimeoutSec 30
        $hit = $meta.urls | Where-Object { $_.filename -like "*$pyTag*win_amd64.whl" } | Select-Object -First 1
        if ($hit) {
            $whlUrl = $hit.url
            break
        }
    } catch {
        Write-Host "[WARN] PyPI metadata fetch failed ($metaUrl): $($_.Exception.Message)"
    }
}

if ($whlUrl) {
    try {
        $whlZip = Join-Path $env:TEMP "bf1_lz4_${pyTag}_win_amd64.zip"
        Write-Host "[INFO] Downloading lz4 wheel: $whlUrl"
        Invoke-WebRequest -Uri $whlUrl -OutFile $whlZip -UseBasicParsing -TimeoutSec 60
        Expand-Archive -Path $whlZip -DestinationPath $siteDir -Force
        Remove-Item $whlZip -Force -ErrorAction SilentlyContinue
    } catch {
        Write-Host "[WARN] Failed to install lz4 wheel (pure-Python fallback will still work): $($_.Exception.Message)"
    }
} else {
    Write-Host "[WARN] Could not resolve lz4 wheel for $pyTag (pure-Python fallback will still work)."
}

& $PyExe -c "import sys; v=sys.version.split()[0]; ok=True
try:
    import lz4.block
    lz='lz4.block C-ext OK'
except Exception:
    lz='pure-Python LZ4 fallback'
print(f'[OK] Portable runtime ready: Python {v} ({lz})')"
if ($LASTEXITCODE -ne 0) {
    throw "Portable Python verification failed."
}

$totalBytes = (Get-ChildItem -Path $OutDir -Recurse -File | Measure-Object -Property Length -Sum).Sum
Write-Host ("[INFO] Runtime size: {0:N1} MB -> {1}" -f ($totalBytes / 1MB), $OutDir)
