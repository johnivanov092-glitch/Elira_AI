@echo off
setlocal
title Elira AI
color 0A

cd /d "%~dp0"
set "REPO_ROOT=%~dp0"
if "%REPO_ROOT:~-1%"=="\" set "REPO_ROOT=%REPO_ROOT:~0,-1%"
set "ELIRA_DATA_DIR=%REPO_ROOT%\data"
set "BACKEND_PY=%REPO_ROOT%\backend\.venv\Scripts\python.exe"
set "BACKEND_ENV=%REPO_ROOT%\backend\.env"
set "BACKEND_ENV_LOCAL=%REPO_ROOT%\backend\.env.local"

set "ELIRA_PLATFORM_ROOT=%REPO_ROOT%"
set "ELIRA_CONFIG_ROOT=%REPO_ROOT%\backend"
set "ELIRA_AGENT_RUNS_DIR=%REPO_ROOT%\.agent\runs"
set "ELIRA_EXTERNAL_BACKEND="
set "ELIRA_START_WINDOW=main"
if /I "%~1"=="--helpnet" set "ELIRA_START_WINDOW=helpnet"
if not defined ELIRA_FS_UNRESTRICTED set "ELIRA_FS_UNRESTRICTED=1"

if exist "%BACKEND_ENV%" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%BACKEND_ENV%") do (
        if not "%%~A"=="" set "%%~A=%%~B"
    )
)
if exist "%BACKEND_ENV_LOCAL%" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%BACKEND_ENV_LOCAL%") do (
        if not "%%~A"=="" set "%%~A=%%~B"
    )
)

if not exist "%BACKEND_PY%" (
    echo [ERROR] Missing backend virtualenv: backend\.venv\Scripts\python.exe
    echo [HINT] Run:
    echo        cd backend
    echo        python -m venv .venv
    echo        .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)

set "VIRTUAL_ENV=%REPO_ROOT%\backend\.venv"
set "PATH=%VIRTUAL_ENV%\Scripts;%REPO_ROOT%\node_modules\.bin;%REPO_ROOT%\frontend\node_modules\.bin;%PATH%"

"%BACKEND_PY%" -I -B "%REPO_ROOT%\scripts\activate_elira.py" --target "%ELIRA_START_WINDOW%"
if "%ERRORLEVEL%"=="0" exit /b 0
if not "%ERRORLEVEL%"=="3" exit /b 1

rem Never terminate a running agent to open a window.
powershell -NoProfile -ExecutionPolicy Bypass -File "%REPO_ROOT%\scripts\backend_preflight.ps1" -RepoRoot "%REPO_ROOT%" -BackendPython "%BACKEND_PY%" -Port 8000
if errorlevel 1 (
    echo [ERROR] Port 8000 is already in use. The running process was left alone.
    exit /b 1
)

if not exist "%REPO_ROOT%\frontend\node_modules\.bin\vite.cmd" (
    call npm.cmd --prefix frontend ci
    if errorlevel 1 exit /b 1
)

rem Embed the Git frontend on the original desktop origin. Cargo reuses unchanged inputs.
if not defined CARGO_TARGET_DIR set "CARGO_TARGET_DIR=%REPO_ROOT%\src-tauri\target"
cargo build --locked --manifest-path "%REPO_ROOT%\src-tauri\Cargo.toml" --features tauri/custom-protocol
if errorlevel 1 exit /b %ERRORLEVEL%
"%BACKEND_PY%" -I -B "%REPO_ROOT%\scripts\activate_elira.py" --start --target "%ELIRA_START_WINDOW%"
exit /b %ERRORLEVEL%
