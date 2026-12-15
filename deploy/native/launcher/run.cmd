@echo off
rem Harbor Transfer Portal - Native Edition launcher (Windows x64).
rem
rem Runs the portal from this folder WITHOUT installation: no Docker, no WSL,
rem no admin rights, no system Python. Copy the portable folder (or unzip the
rem portable archive) anywhere, then double-click run.cmd or run it from cmd.
rem
rem   run.cmd            start the portal and open the browser
rem   run.cmd start      same as above
rem   run.cmd foreground run in this window (Ctrl+C to stop)
rem   run.cmd stop       stop a portal started by this launcher
rem   run.cmd status     report whether /api/health answers
rem   run.cmd verify     re-check bundled files against bundle-manifest.json
rem   run.cmd help       show this help
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
if errorlevel 1 exit /b 2

set "ACTION=%~1"
if "%ACTION%"=="" set "ACTION=start"
if not "%~2"=="" goto usage
if /I "%ACTION%"=="help" goto help
if /I "%ACTION%"=="-h" goto help
if /I "%ACTION%"=="--help" goto help
if /I "%ACTION%"=="start" goto start
if /I "%ACTION%"=="foreground" goto foreground
if /I "%ACTION%"=="stop" goto stop
if /I "%ACTION%"=="status" goto status
if /I "%ACTION%"=="verify" goto verify
goto usage

:help
echo Harbor Transfer Portal - Native Edition (Windows x64, portable, no install)
echo   run.cmd            start the portal and open the browser
echo   run.cmd start      same as above
echo   run.cmd foreground run in this window
echo   run.cmd stop       stop the portal
echo   run.cmd status     check /api/health
echo   run.cmd verify     verify bundle-manifest.json
echo   run.cmd help       show this help
exit /b 0

:usage
echo Usage: run.cmd [start^|foreground^|stop^|status^|verify^|help]
exit /b 2

:resolve_python
set "PY="
if exist "%~dp0python\runtime\Scripts\python.exe" set "PY=%~dp0python\runtime\Scripts\python.exe"
if not defined PY if exist "%~dp0python\runtime\python.exe" set "PY=%~dp0python\runtime\python.exe"
if not defined PY (
  echo ERROR: embedded Python runtime not found under python\runtime ^(invalid bundle^)
  exit /b 2
)
exit /b 0

:verify
call :resolve_python || exit /b 2
"%PY%" "%~dp0bundle_manifest.py" --verify --root "%~dp0."
exit /b %ERRORLEVEL%

:sethealth
set "HOST=127.0.0.1"
if defined HTP_BIND_HOST set "HOST=%HTP_BIND_HOST%"
set "PORT=8000"
if defined HTP_PORT set "PORT=%HTP_PORT%"
set "HEALTH_URL=http://%HOST%:%PORT%/api/health"
exit /b 0

:health
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 '%HEALTH_URL%'; exit 0 } catch { exit 1 }"
exit /b %ERRORLEVEL%

:wait_health
rem Poll the real API instead of sleeping a fixed amount of time.
set /a WAITED=0
:wait_health_loop
call :health >nul 2>&1
if not errorlevel 1 (
  echo portal healthy: %HEALTH_URL%
  exit /b 0
)
if %WAITED% GEQ 120 (
  echo ERROR: portal did not become healthy at %HEALTH_URL% ^(see data\logs^)
  exit /b 1
)
set /a WAITED+=1
powershell -NoProfile -Command "Start-Sleep -Milliseconds 1000" >nul 2>&1
goto wait_health_loop

:status
call :sethealth
call :health
if errorlevel 1 (
  echo portal not responding at %HEALTH_URL%
  exit /b 1
)
echo portal healthy: %HEALTH_URL%
exit /b 0

:stop
if not exist "%~dp0data\run\portal.pid" (
  echo no portal started by this launcher
  exit /b 0
)
set /p PID=<"%~dp0data\run\portal.pid"
rem Graceful first (SIGINT-equivalent via a clean console close is not reliable
rem on Windows, so we ask politely, wait, then force within a bounded timeout).
taskkill /PID %PID% /T >nul 2>&1
set /a WAITED=0
:stop_wait
tasklist /FI "PID eq %PID%" 2>nul | find "%PID%" >nul 2>&1
if errorlevel 1 goto stop_done
if %WAITED% GEQ 15 goto stop_force
set /a WAITED+=1
powershell -NoProfile -Command "Start-Sleep -Milliseconds 1000" >nul 2>&1
goto stop_wait
:stop_force
taskkill /PID %PID% /T /F >nul 2>&1
:stop_done
del /q "%~dp0data\run\portal.pid" >nul 2>&1
call :sethealth
call :health >nul 2>&1
if not errorlevel 1 (
  echo WARNING: portal still answers at %HEALTH_URL% after stop
  exit /b 1
)
echo stopped portal pid %PID%
exit /b 0

:prepare
if not exist "%~dp0data" mkdir "%~dp0data"
for %%D in (database packages incoming outgoing receipts tmp secrets logs run) do (
  if not exist "%~dp0data\%%D" mkdir "%~dp0data\%%D"
)
set "JWT_SECRET_FILE=%~dp0data\secrets\jwt-secret"
if defined JWT_SECRET goto prepared
if exist "%JWT_SECRET_FILE%" goto read_secret
"%PY%" -c "import secrets,pathlib; p=pathlib.Path(r'%JWT_SECRET_FILE%'); p.write_text(secrets.token_urlsafe(48)+chr(10), encoding='utf-8')"
:read_secret
set /p JWT_SECRET=<"%JWT_SECRET_FILE%"
:prepared
if not defined DATABASE_URL set "DATABASE_URL=sqlite:///%~dp0data/database/harbor-transfer-portal.db"
if not defined PORTAL_HTTP_BIND set "PORTAL_HTTP_BIND=127.0.0.1"
if not defined REGISTRY_TOOL set "REGISTRY_TOOL=regctl"
if not defined REGCTL_BINARY set "REGCTL_BINARY=%~dp0bin\regctl.exe"
if not defined HELM_BINARY set "HELM_BINARY=%~dp0bin\helm.exe"
if not defined HTP_STATIC_DIR set "HTP_STATIC_DIR=%~dp0app\frontend"
if not defined SKOPEO_PAYLOAD_ROOT set "SKOPEO_PAYLOAD_ROOT=%~dp0data"
if not defined SKOPEO_TEMP_ROOT set "SKOPEO_TEMP_ROOT=%~dp0data\tmp"
if not defined BUNDLE_PAYLOAD_ROOT set "BUNDLE_PAYLOAD_ROOT=%~dp0data"
set "PATH=%~dp0bin;%PATH%"
set "BUNDLE_ROOT=%~dp0."
set "PORTAL_HTTP_PORT=%PORT%"
exit /b 0

:start
call :resolve_python || exit /b 2
call :prepare || exit /b 2
pushd "%~dp0app"
"%PY%" -m alembic -c alembic.ini upgrade head
popd
if errorlevel 1 exit /b 1
if not exist "%~dp0data\run" mkdir "%~dp0data\run"
rem Resolve the interpreter and the health URL in this scope so the child can
rem inherit them; start it hidden and record its PID for a bounded stop.
rem Use a RELATIVE --app-dir (cwd is app\) so a non-ASCII bundle path (spaces,
rem Cyrillic) never has to travel through Start-Process argument quoting.
set "HTP_NO_BROWSER=1"
call :sethealth
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $log = Join-Path $env:BUNDLE_ROOT 'app\portal-child.log'; $p = Start-Process -FilePath $env:PY -ArgumentList '-m','uvicorn','portal_main:app','--host','127.0.0.1','--port',('%PORT%'),'--app-dir','.','--no-access-log' -WorkingDirectory (Join-Path $env:BUNDLE_ROOT 'app') -RedirectStandardOutput $log -RedirectStandardError ($log + '.err') -WindowStyle Hidden -PassThru; $p.Id | Out-File -Encoding ascii (Join-Path $env:BUNDLE_ROOT 'data\run\portal.pid')"
if errorlevel 1 (
  echo ERROR: failed to start the portal process
  exit /b 1
)
call :wait_health || exit /b 1
if not defined HTP_NO_BROWSER start "" "http://127.0.0.1:%PORT%/"
exit /b 0

:foreground
call :resolve_python || exit /b 2
call :prepare || exit /b 2
pushd "%~dp0app"
"%PY%" -m uvicorn portal_main:app --host 127.0.0.1 --port 8000 --app-dir "%~dp0app" --no-access-log
popd
exit /b %ERRORLEVEL%
