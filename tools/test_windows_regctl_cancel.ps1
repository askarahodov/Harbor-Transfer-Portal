<#
.SYNOPSIS
    Prove that a timed-out/cancelled regctl transfer terminates its whole
    process tree on a real Windows host (#672).

.DESCRIPTION
    The unit test (backend/tests/test_regctl_service.py) proves the tree-kill
    structurally. This script runs it against the regctl.exe that ships in the
    portable bundle on windows-latest:

    * regctl is pointed at a black-hole host (TEST-NET-1 / registry-1) so the
      request hangs;
    * AsyncioCommandRunner.run must hit the timeout and raise regctl_timeout;
    * afterwards no regctl.exe must remain (checked twice: from Python via
      tasklist and again from PowerShell).

    Exit code 0 only when the timeout fired and nothing survived.
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$Bundle
)

$ErrorActionPreference = 'Stop'

$regctl = Join-Path $Bundle 'bin\regctl.exe'
$py = Join-Path $Bundle 'python\runtime\Scripts\python.exe'
if (-not (Test-Path $py)) {
    # python-build-standalone layout: the interpreter sits directly in runtime/
    $py = Join-Path $Bundle 'python\runtime\python.exe'
}
$appDir = Join-Path $Bundle 'app'
$tempRoot = Join-Path $env:RUNNER_TEMP 'regctl-cancel-tmp'
$script = Join-Path $env:RUNNER_TEMP 'regctl_cancel_check.py'

foreach ($path in @($regctl, $py, $appDir)) {
    if (-not (Test-Path $path)) { throw "required bundle path missing: $path" }
}
New-Item -ItemType Directory -Force -Path $tempRoot | Out-Null

$body = @"
import asyncio, json, os, subprocess, sys
sys.path.insert(0, os.environ["HTP_APP_DIR"])
from app.config import Settings
from app.services.regctl_service import AsyncioCommandRunner, RegctlServiceError

def regctl_pids():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq regctl.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True, check=False).stdout
    return [line for line in out.splitlines() if "regctl.exe" in line.lower()]

async def main():
    settings = Settings(_env_file=None, regctl_binary=os.environ["REGCTL_BINARY"],
                        regctl_timeout_seconds=3, regctl_temp_root=os.environ["HTP_TEMP"])
    runner = AsyncioCommandRunner(settings.regctl_temp_root)
    argv = (settings.regctl_binary, "manifest", "head",
            "--host", "registry-1.docker.io", "docker.io/library/busybox:latest")
    timed_out = False
    try:
        await runner.run(argv, timeout_seconds=3, output_limit_bytes=4096)
    except RegctlServiceError as exc:
        timed_out = exc.code == "regctl_timeout"
    await asyncio.sleep(2)
    leftover = regctl_pids()
    print(json.dumps({"timed_out": timed_out, "leftover": leftover}))
    if not timed_out:
        raise SystemExit("regctl did not hit the timeout path")
    if leftover:
        raise SystemExit("regctl process tree survived the timeout: %s" % leftover)

asyncio.run(main())
"@
Set-Content -Path $script -Value $body -Encoding UTF8

$env:HTP_APP_DIR = $appDir
$env:REGCTL_BINARY = $regctl
$env:HTP_TEMP = $tempRoot

& $py $script
if ($LASTEXITCODE -ne 0) { throw 'regctl timeout/cancel check failed' }

# Second, independent look from PowerShell: no regctl.exe may remain.
$left = & tasklist /FI "IMAGENAME eq regctl.exe" /FO CSV /NH
if ($left -match 'regctl\.exe') {
    throw "regctl.exe still running after timeout: $left"
}

Write-Host 'regctl process tree terminated cleanly after timeout'
exit 0
