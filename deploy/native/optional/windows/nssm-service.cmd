@echo off
rem OPTIONAL TEMPLATE - untested. Register the portable bundle as a Windows
rem service with NSSM (https://nssm.cc). The portable bundle itself needs no
rem install; this is only for hosts that want an auto-start service.
rem
rem Usage (elevated):
rem   nssm-service.cmd install  <bundle-dir> [service-name]
rem   nssm-service.cmd remove   [service-name]
setlocal EnableExtensions DisableDelayedExpansion
set "SERVICE=HarborTransferPortal"
set "ACTION=%~1"
if /I "%ACTION%"=="install" goto install
if /I "%ACTION%"=="remove" goto remove
echo Usage: nssm-service.cmd install ^<bundle-dir^> [service-name] ^| remove [service-name]
exit /b 2

:install
set "BUNDLE=%~2"
if not "%~3"=="" set "SERVICE=%~3"
if "%BUNDLE%"=="" (
  echo ERROR: bundle directory required
  exit /b 2
)
if not exist "%BUNDLE%\run.cmd" (
  echo ERROR: %BUNDLE% does not look like a portable bundle ^(run.cmd missing^)
  exit /b 2
)
where nssm >nul 2>&1 || (
  echo ERROR: nssm.exe not found on PATH
  exit /b 2
)
nssm install "%SERVICE%" "%BUNDLE%\run.cmd" foreground
nssm set "%SERVICE%" AppDirectory "%BUNDLE%"
nssm set "%SERVICE%" AppStdout "%BUNDLE%\data\logs\service.out.log"
nssm set "%SERVICE%" AppStderr "%BUNDLE%\data\logs\service.err.log"
nssm set "%SERVICE%" Start SERVICE_AUTO_START
nssm start "%SERVICE%"
exit /b %ERRORLEVEL%

:remove
if not "%~2"=="" set "SERVICE=%~2"
nssm stop "%SERVICE%"
nssm remove "%SERVICE%" confirm
exit /b %ERRORLEVEL%
