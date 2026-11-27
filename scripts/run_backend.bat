@echo off
setlocal

set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "REPO_ROOT=%%~fI"
set "BACKEND_DIR=%REPO_ROOT%\backend"
set "BACKEND_PY=%BACKEND_DIR%\.venv\Scripts\python.exe"
set "ELIRA_DATA_DIR=%REPO_ROOT%\data"
set "BACKEND_ENV=%BACKEND_DIR%\.env"
set "BACKEND_ENV_LOCAL=%BACKEND_DIR%\.env.local"

cd /d "%BACKEND_DIR%"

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

powershell -NoProfile -ExecutionPolicy Bypass -File "%REPO_ROOT%\scripts\backend_preflight.ps1" -RepoRoot "%REPO_ROOT%" -BackendPython "%BACKEND_PY%" -Port 8000
if "%ERRORLEVEL%"=="10" (
  echo [INFO] An Elira backend is already running on port 8000.
  exit /b 0
)
if errorlevel 1 exit /b 1

if not exist "%BACKEND_PY%" (
  py -m venv .venv
  if errorlevel 1 exit /b 1
  "%BACKEND_PY%" -m pip install -r requirements.txt
  if errorlevel 1 exit /b 1
)

call ".venv\Scripts\activate.bat"
"%BACKEND_PY%" -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
exit /b %ERRORLEVEL%
