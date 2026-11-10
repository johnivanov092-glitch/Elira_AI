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

rem Installed Foundation is registered under administrator-owned HKLM. A stopped
rem or broken service must never silently select the same-user supervisor.
set "FOUNDATION_ROOT="
for /f "tokens=2,*" %%A in ('%SystemRoot%\System32\reg.exe query "HKLM\SOFTWARE\Elira\EliraFoundation" /v InstallRoot /reg:64 2^>nul') do (
    if "%%A"=="REG_SZ" set "FOUNDATION_ROOT=%%B"
)
if defined FOUNDATION_ROOT (
    "%FOUNDATION_ROOT%\python\python.exe" -I -S -B "%FOUNDATION_ROOT%\host\foundation_client.py" open --wait --timeout 0
    if errorlevel 1 (
        echo [ERROR] Foundation could not start the application. No unmanaged backend was started.
        pause
        exit /b 1
    )
    rem Visibility relay only: the installed service remains the sole lifecycle owner.
    if "%~1"=="--helpnet" (
        "%FOUNDATION_ROOT%\python\python.exe" -I -S -B "%REPO_ROOT%\scripts\activate_elira.py" --target helpnet
    ) else (
        "%FOUNDATION_ROOT%\python\python.exe" -I -S -B "%REPO_ROOT%\scripts\activate_elira.py" --target main
    )
    if errorlevel 1 (
        echo [ERROR] The running Elira window could not be restored. No second backend was started.
        pause
        exit /b 1
    )
    exit /b 0
)
if exist "%ProgramFiles%\EliraFoundation" (
    echo [ERROR] Foundation installation is incomplete. Repair its installation before launching.
    pause
    exit /b 1
)

rem Owner default: full local filesystem access for the agent (private,
rem single-owner local tool). Set BEFORE the .env/.env.local load below so you can
rem opt back INTO the project-root sandbox with ELIRA_FS_UNRESTRICTED=0 in
rem backend\.env.local (or a pre-set env var). Code default stays OFF (secure);
rem this launcher is what turns it on by default.
if not defined ELIRA_FS_UNRESTRICTED set "ELIRA_FS_UNRESTRICTED=1"

echo.
echo [INFO] Startup order: backend ^> Tauri
echo [INFO] Runtime data dir: %ELIRA_DATA_DIR%
echo [INFO] Core deps: backend\requirements.txt and npm install
echo [INFO] Optional deps: backend\requirements-optional.txt
echo [INFO] Missing optional packages only disable vector memory and screenshot.
echo [INFO] Check Dashboard for Project Brain and Runtime warnings.
echo.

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

rem Managed releases inherit the same canonical env configuration as development.
if exist "%REPO_ROOT%\.runtime\releases\enabled" (
    echo [INFO] Starting the installed release: verifying files, then backend and desktop.
    echo [INFO] This mode uses one launcher window. The first check can take a few seconds.
    "%BACKEND_PY%" "%REPO_ROOT%\scripts\elira_release.py" --platform "%REPO_ROOT%" run
    if errorlevel 1 (
        echo [ERROR] Release startup failed. See the message above and .runtime\releases\logs.
        pause
        exit /b 1
    )
    exit /b 0
)

if not exist "node_modules" (
    echo [0/3] Installing root npm dependencies...
    call npm.cmd install
    if errorlevel 1 (
        echo [ERROR] npm install failed
        pause
        exit /b 1
    )
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%REPO_ROOT%\scripts\backend_preflight.ps1" -RepoRoot "%REPO_ROOT%" -BackendPython "%BACKEND_PY%" -Port 8000 -AutoStopEliraBackend
set "PREFLIGHT_EXIT=%ERRORLEVEL%"

if "%PREFLIGHT_EXIT%"=="20" (
    echo.
    echo [ERROR] Port 8000 already belongs to another process.
    echo [HINT] Close the conflicting backend and retry.
    pause
    exit /b 1
)

if "%PREFLIGHT_EXIT%"=="21" (
    echo.
    echo [ERROR] Failed to stop the previous Elira backend automatically.
    echo [HINT] Close it manually and retry.
    pause
    exit /b 1
)

set "BACKEND_FRESH=0"
set "BACKEND_LOG=%REPO_ROOT%\backend\backend.log"

if "%PREFLIGHT_EXIT%"=="11" (
    echo [1/3] Waiting for port 8000 to release after AutoStop...
    rem Windows can hold the socket in TIME_WAIT after kill - poll until truly free.
    powershell -NoProfile -ExecutionPolicy Bypass -Command "for ($i = 0; $i -lt 20; $i++) { $b = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue; if (-not $b) { Write-Host ('[OK] Port free after ' + ($i * 250) + ' ms.'); break }; Start-Sleep -Milliseconds 250 }"
    echo [1/3] Restarting Elira backend on 127.0.0.1:8000 ^(stdout -^> backend\backend.log^)...
    if exist "%BACKEND_LOG%" del "%BACKEND_LOG%" >nul 2>&1
    start /min "Elira Backend" cmd /c "set ELIRA_DATA_DIR=%ELIRA_DATA_DIR%&& set ELIRA_FS_UNRESTRICTED=%ELIRA_FS_UNRESTRICTED%&& cd /d %REPO_ROOT%\backend && .venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 >> %BACKEND_LOG% 2>&1"
    set "BACKEND_FRESH=1"
) else (
    if "%PREFLIGHT_EXIT%"=="0" (
        echo [1/3] Starting backend on 127.0.0.1:8000 ^(stdout -^> backend\backend.log^)...
        if exist "%BACKEND_LOG%" del "%BACKEND_LOG%" >nul 2>&1
        start /min "Elira Backend" cmd /c "set ELIRA_DATA_DIR=%ELIRA_DATA_DIR%&& set ELIRA_FS_UNRESTRICTED=%ELIRA_FS_UNRESTRICTED%&& cd /d %REPO_ROOT%\backend && .venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 >> %BACKEND_LOG% 2>&1"
        set "BACKEND_FRESH=1"
    ) else (
        echo [1/3] Reusing existing backend on 127.0.0.1:8000...
    )
)

rem Health-check loop: poll /health for up to 30 seconds before launching Tauri.
rem Without this, a crashed backend just produced a silent frontend retry-loop.
echo [1/3] Waiting for backend health on 127.0.0.1:8000/health (up to 30 sec)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ok = $false; for ($i = 0; $i -lt 30; $i++) { try { $r = Invoke-RestMethod 'http://127.0.0.1:8000/health' -TimeoutSec 1 -ErrorAction Stop; if ($r.service -eq 'elira-ai-api') { $ok = $true; Write-Host ('[OK] Backend up after ' + ($i + 1) + ' sec.'); break } } catch {}; Start-Sleep -Seconds 1 }; if (-not $ok) { exit 30 }"
if errorlevel 30 (
    echo.
    echo [ERROR] Backend is not responding on http://127.0.0.1:8000/health after 30 seconds.
    if "%BACKEND_FRESH%"=="1" (
        echo [HINT] Last 40 lines of backend\backend.log:
        echo ----------------------------------------------------------------------
        if exist "%BACKEND_LOG%" (
            powershell -NoProfile -Command "Get-Content '%BACKEND_LOG%' -Tail 40"
        ) else (
            echo [no log file found - start /min cmd likely failed to launch python]
        )
        echo ----------------------------------------------------------------------
        echo [HINT] Common causes:
        echo          - missing core dependency  : cd backend ^&^& .venv\Scripts\pip install -r requirements.txt
        echo          - corrupted .venv          : delete backend\.venv and recreate
        echo          - port 8000 stuck on dead process : reboot or kill it with `taskkill /PID ^<pid^> /F`
    ) else (
        echo [HINT] The previous Elira backend that preflight tried to reuse is unresponsive.
        echo [HINT] Close any "Elira Backend" cmd window and rerun Elira.bat.
    )
    pause
    exit /b 1
)

echo [2/3] Starting Tauri dev shell...
rem Tell Rust setup handler that backend was started externally (Phase 7 fix).
set "ELIRA_EXTERNAL_BACKEND=1"
call npm.cmd run tauri dev
set "TAURI_EXIT=%ERRORLEVEL%"

rem --- App window closed -> stop the backend this launcher started. ---
rem Previously the backend was left running in its own window, which orphaned it
rem on port 8000 and forced a manual close / kill_elira.bat. Now it shuts down
rem with the app. /T kills the whole tree (cmd window -> python -> uvicorn
rem reloader+worker); the port sweep is a backstop for an orphaned worker.
echo [3/3] Stopping Elira backend...
taskkill /F /T /FI "WINDOWTITLE eq Elira Backend*" >nul 2>&1
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8000" ^| findstr "LISTENING"') do taskkill /F /T /PID %%a >nul 2>&1
echo [3/3] Backend stopped.

if not "%TAURI_EXIT%"=="0" (
    echo.
    echo [ERROR] Tauri dev exited with an error.
    echo [HINT] Try:
    echo        npm install
    echo        npm run tauri dev
    pause
    exit /b 1
)

echo.
echo [INFO] If the dashboard showed missing packages, install backend\requirements-optional.txt
echo.

endlocal
exit /b 0
