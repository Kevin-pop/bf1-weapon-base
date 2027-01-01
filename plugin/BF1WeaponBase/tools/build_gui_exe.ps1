<#
.SYNOPSIS
    Package split_mod_gui.py into a standalone zero-dependency Windows executable
    (BF1ModSplitter.exe) for offline distribution without requiring Python.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\plugin\BF1WeaponBase\tools\build_gui_exe.ps1 -InstallPyInstaller
#>
param(
    [string]$Python = "",
    [string]$OutDir = "",
    [string]$Name = "BF1ModSplitter",
    [switch]$InstallPyInstaller
)

$ErrorActionPreference = "Stop"

$ToolsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginDir = Split-Path -Parent $ToolsDir
if (-not $OutDir) {
    $OutDir = Join-Path $PluginDir "bin"
}
$EntryScript = Join-Path $ToolsDir "split_mod_gui.py"
$QaDoc = Join-Path $ToolsDir "QA.md"
if (-not (Test-Path $EntryScript)) {
    throw "Entry script not found: $EntryScript"
}

function Find-RealPython {
    param([string]$Requested)
    if ($Requested) {
        if (-not (Test-Path $Requested)) {
            throw "Specified Python executable not found: $Requested"
        }
        return (Resolve-Path $Requested).Path
    }
    $candidates = @()
    foreach ($cmdName in @("python", "python3")) {
        $found = Get-Command $cmdName -All -ErrorAction SilentlyContinue
        foreach ($item in $found) {
            if ($item.Source -and ($item.Source -notmatch "WindowsApps")) {
                $candidates += $item.Source
            }
        }
    }
    $commonPatterns = @(
        "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe",
        "$env:USERPROFILE\.workbuddy\binaries\python\versions\*\python.exe"
    )
    foreach ($pat in $commonPatterns) {
        foreach ($hit in (Get-Item $pat -ErrorAction SilentlyContinue)) {
            $candidates += $hit.FullName
        }
    }
    foreach ($c in ($candidates | Select-Object -Unique)) {
        try {
            & $c -c "import sys" *> $null
            if ($LASTEXITCODE -eq 0) {
                return $c
            }
        } catch {
        }
    }
    throw "No usable Python 3.10+ found (Microsoft Store stubs skipped). Pass -Python <path>."
}

$PyExe = Find-RealPython -Requested $Python
Write-Host "Using Python: $PyExe"

& $PyExe -c "import PyInstaller" *> $null
if ($LASTEXITCODE -ne 0) {
    if (-not $InstallPyInstaller) {
        throw "PyInstaller is not installed in '$PyExe'. Re-run with -InstallPyInstaller or run: `"$PyExe`" -m pip install pyinstaller"
    }
    Write-Host "Installing PyInstaller..."
    & $PyExe -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to install PyInstaller (exit code $LASTEXITCODE)."
    }
}

New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
$TempRoot = Join-Path $env:TEMP ("bf1_gui_build_" + [guid]::NewGuid().ToString("N"))
$WorkPath = Join-Path $TempRoot "work"
$SpecPath = Join-Path $TempRoot "spec"
New-Item -ItemType Directory -Path $WorkPath -Force | Out-Null
New-Item -ItemType Directory -Path $SpecPath -Force | Out-Null

try {
    Write-Host "Building standalone executable: $Name.exe ..."
    $ExtraArgs = @()
    if (Test-Path $QaDoc) {
        $ExtraArgs += @("--add-data", "$QaDoc;.")
    }
    $GuiStaticDir = Join-Path $ToolsDir "gui_static"
    if (Test-Path $GuiStaticDir) {
        $ExtraArgs += @("--add-data", "$GuiStaticDir;gui_static")
    }
    & $PyExe -c "import lz4.block" *> $null
    if ($LASTEXITCODE -eq 0) {
        $ExtraArgs += @("--hidden-import", "lz4.block")
    }
    & $PyExe -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --console `
        --name $Name `
        --paths $ToolsDir `
        --hidden-import split_mod `
        --hidden-import split_mod_core `
        --hidden-import export_base_assets `
        @ExtraArgs `
        --distpath $OutDir `
        --workpath $WorkPath `
        --specpath $SpecPath `
        $EntryScript

    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed with exit code $LASTEXITCODE."
    }
} finally {
    Remove-Item $TempRoot -Recurse -Force -ErrorAction SilentlyContinue
}

$ExePath = Join-Path $OutDir "$Name.exe"
if (-not (Test-Path $ExePath)) {
    throw "Expected output not found: $ExePath"
}
$Info = Get-Item $ExePath
$Hash = (Get-FileHash -Path $ExePath -Algorithm SHA256).Hash
Write-Host ""
Write-Host "Build succeeded!"
Write-Host "  Output : $($Info.FullName)"
Write-Host ("  Size   : {0:N2} MB ({1} bytes)" -f ($Info.Length / 1MB), $Info.Length)
Write-Host "  SHA-256: $Hash"
