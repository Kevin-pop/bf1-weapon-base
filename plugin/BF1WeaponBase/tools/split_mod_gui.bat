@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
set "SCRIPT=%~dp0split_mod_gui.py"
set "EMBED_DIR=%~dp0_py_embed"
set "EMBED_PY=%EMBED_DIR%\python.exe"
set "PYTHON_EXE="
set "USE_PY="

if exist "%EMBED_PY%" (
    "%EMBED_PY%" -c "import sys" >nul 2>nul
    if !errorlevel!==0 (
        set "PYTHON_EXE=%EMBED_PY%"
        goto :run
    )
)

where py >nul 2>nul
if !errorlevel!==0 (
    py -3 -c "import sys" >nul 2>nul
    if !errorlevel!==0 (
        set "USE_PY=1"
        goto :run
    )
)

for /f "delims=" %%I in ('where python 2^>nul') do (
    if not defined PYTHON_EXE (
        echo %%I | findstr /i "WindowsApps" >nul
        if errorlevel 1 (
            "%%I" -c "import sys" >nul 2>nul
            if !errorlevel!==0 set "PYTHON_EXE=%%I"
        )
    )
)

if not defined PYTHON_EXE (
    for /f "delims=" %%I in ('where python3 2^>nul') do (
        if not defined PYTHON_EXE (
            echo %%I | findstr /i "WindowsApps" >nul
            if errorlevel 1 (
                "%%I" -c "import sys" >nul 2>nul
                if !errorlevel!==0 set "PYTHON_EXE=%%I"
            )
        )
    )
)

if not defined PYTHON_EXE (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
        if not defined PYTHON_EXE if exist "%%D\python.exe" (
            "%%D\python.exe" -c "import sys" >nul 2>nul
            if !errorlevel!==0 set "PYTHON_EXE=%%D\python.exe"
        )
    )
)

if not defined PYTHON_EXE (
    for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do (
        if not defined PYTHON_EXE if exist "%%D\python.exe" (
            "%%D\python.exe" -c "import sys" >nul 2>nul
            if !errorlevel!==0 set "PYTHON_EXE=%%D\python.exe"
        )
    )
)

if defined PYTHON_EXE goto :run

echo [INFO] No local Python 3.10+ found (Microsoft Store stubs were skipped).
echo [INFO] Building portable Python 3.12.10 + lz4 runtime (~22 MB) at:
echo        %EMBED_DIR%
echo [INFO] No system installation or registry changes will be made.
echo.

if exist "%~dp0build_portable_runtime.ps1" (
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_portable_runtime.ps1" -OutDir "%EMBED_DIR%"
) else (
    powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $dir='%EMBED_DIR%'; $zip=Join-Path $env:TEMP 'bf1_py_embed_31210.zip'; $urls=@('https://mirrors.huaweicloud.com/python/3.12.10/python-3.12.10-embed-amd64.zip','https://npmmirror.com/mirrors/python/3.12.10/python-3.12.10-embed-amd64.zip','https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip'); $ok=$false; foreach($u in $urls){ try{ Write-Host ('Downloading: ' + $u); Invoke-WebRequest -Uri $u -OutFile $zip -UseBasicParsing -TimeoutSec 60; $ok=$true; break } catch { Write-Host ('Failed: ' + $_.Exception.Message) } }; if(-not $ok){ exit 2 }; if(Test-Path $dir){ Remove-Item $dir -Recurse -Force }; New-Item -ItemType Directory -Path $dir -Force | Out-Null; Expand-Archive -Path $zip -DestinationPath $dir -Force; Remove-Item $zip -Force -ErrorAction SilentlyContinue"
)
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to download portable Python automatically.
    echo Please check your network or install Python 3.10+ from https://www.python.org/
    pause
    exit /b 1
)

if exist "%EMBED_PY%" (
    "%EMBED_PY%" -c "import sys" >nul 2>nul
    if !errorlevel!==0 (
        set "PYTHON_EXE=%EMBED_PY%"
        echo [INFO] Portable Python ready.
        goto :run
    )
)

echo [ERROR] Portable Python extraction succeeded but python.exe failed to run.
pause
exit /b 1

:run
if defined USE_PY (
    echo Using Python: py -3
    py -3 -B "%SCRIPT%" --reload %*
) else (
    echo Using Python: %PYTHON_EXE%
    "%PYTHON_EXE%" -B "%SCRIPT%" --reload %*
)
if errorlevel 1 (
    set "RC=!errorlevel!"
    echo.
    echo [ERROR] Process exited with code !RC!.
    pause
    exit /b !RC!
)
