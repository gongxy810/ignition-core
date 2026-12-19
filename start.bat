@echo off
rem IGNITION one-click start: frees port 8765 (asks first; "start.bat /y" skips the prompt), then runs the backend from backend\.venv.
rem The backend also serves the built frontend (frontend\dist) at http://127.0.0.1:8765/
setlocal
chcp 65001 >nul
set "ROOT=%~dp0"
set "PY=%ROOT%backend\.venv\Scripts\python.exe"
set "PORT=8765"
set "PYTHONUTF8=1"
set "GUARD_ARGS="
if /i "%~1"=="/y" set "GUARD_ARGS=-Yes"

if not exist "%PY%" (
  echo [ERROR] Python venv not found: %PY%
  echo Create it:  cd backend ^&^& py -3.12 -m venv .venv ^&^& .venv\Scripts\python.exe -m pip install -r requirements.txt
  pause
  exit /b 1
)

if not exist "%ROOT%frontend\dist\index.html" (
  echo [WARN] frontend\dist not found - the page at / will be missing.
  echo        Build it once:  cd frontend ^&^& npm run build
  echo.
)

echo [1/2] Checking port %PORT% ...
powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%scripts\port_guard.ps1" -Port %PORT% %GUARD_ARGS%
if errorlevel 3 (
  echo [ERROR] Port %PORT% could not be freed. Backend not started.
  pause
  exit /b 1
)
if errorlevel 2 (
  echo [1/2] Keeping the process already on port %PORT%.
  echo       Open http://127.0.0.1:%PORT%/ in your browser.
  pause
  exit /b 0
)
if errorlevel 1 (
  echo [ERROR] Port check failed. Backend not started.
  pause
  exit /b 1
)

echo.
echo [2/2] Starting IGNITION backend on port %PORT% ...
echo ============================================================
echo   Open in browser:  http://127.0.0.1:%PORT%/
echo   Stop:             Ctrl+C in this window (drains the write queue)
echo ============================================================
echo.
rem Background watcher: opens the browser once /api/health answers (max 30 s); never blocks this window.
start "" /b powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "%ROOT%scripts\open_when_ready.ps1" -Port %PORT% -TimeoutSec 30
cd /d "%ROOT%backend"
"%PY%" -m app
echo.
echo Backend exited (code %errorlevel%).
pause
endlocal
