$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$logDirectory = Join-Path $root 'tmp'
$python = Join-Path $root '.venv\Scripts\python.exe'
$composeFile = Join-Path $root 'docker-compose.local.yml'
$frontendPort = 5174
$runStamp = Get-Date -Format 'yyyyMMdd-HHmmss'
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null

function Write-StartupLog([string]$Message) {
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -LiteralPath (Join-Path $logDirectory 'opspilot-startup.log') -Value $line -Encoding UTF8
    Write-Host $line
}

function Wait-UntilReady([scriptblock]$Probe, [int]$Seconds) {
    $timeout = [Diagnostics.Stopwatch]::StartNew()
    do {
        if (& $Probe) { return $true }
        Start-Sleep -Milliseconds 750
    } while ($timeout.Elapsed.TotalSeconds -lt $Seconds)
    return $false
}

function Test-OpsPilotApi([int]$Port) {
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -UseBasicParsing -TimeoutSec 3
        return $health.status -eq 'ok' -and $health.service -eq 'it-incident-backend'
    } catch {
        return $false
    }
}

function Test-OpsPilotFrontend {
    try {
        $page = Invoke-WebRequest -Uri "http://127.0.0.1:$frontendPort/" -UseBasicParsing -TimeoutSec 3
        return $page.StatusCode -eq 200 -and $page.Content -match '<title>OpsPilot' -and
            $page.Content -match 'id="app"' -and (Test-OpsPilotApi $frontendPort)
    } catch {
        return $false
    }
}

function Start-OpsPilotServer([string]$Name, [int]$Port, [scriptblock]$Check) {
    if (& $Check) {
        Write-StartupLog "OpsPilot $Name already ready on port $Port."
        return
    }
    if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
        throw "Port $Port is in use, but OpsPilot $Name failed its health check."
    }

    $stdout = Join-Path $logDirectory "opspilot-$Name-$runStamp.out.log"
    $stderr = Join-Path $logDirectory "opspilot-$Name-$runStamp.err.log"
    $launcher = Start-Process -FilePath $python -ArgumentList @('local_run.py', $Name) `
        -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $stdout `
        -RedirectStandardError $stderr -PassThru
    $ready = Wait-UntilReady -Seconds 45 -Probe { $launcher.HasExited -or (& $Check) }
    if (-not $ready -or -not (& $Check)) {
        throw "OpsPilot $Name did not become ready. See $stderr."
    }
    Write-StartupLog "OpsPilot $Name ready on port $Port."
}

function Test-DockerReady {
    try {
        & $docker --context $dockerContext info --format '{{.ServerVersion}}' 2>$null | Out-Null
        return $LASTEXITCODE -eq 0
    } catch {
        return $false
    }
}

$mutex = [Threading.Mutex]::new($false, 'Local\OpsPilot-Local-Startup-5174')
$ownsMutex = $false
try {
    try { $ownsMutex = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $ownsMutex = $true }
    if (-not $ownsMutex) { return }

    Set-Location -LiteralPath $root
    Write-StartupLog 'Starting the local OpsPilot workbench.'
    if (-not (Test-Path -LiteralPath $python)) { throw 'The OpsPilot virtual environment is missing.' }
    $backendPort = @'
import os
from local_run import load_local_env

load_local_env()
if os.getenv('HOST', '127.0.0.1') != '127.0.0.1':
    raise SystemExit('Expected a loopback OpsPilot backend.')
print(int(os.getenv('PORT', '8003')))
'@ | & $python -
    if ($LASTEXITCODE -ne 0) { throw 'Cannot load the local OpsPilot backend settings.' }

    $docker = (Get-Command docker.exe).Source
    $dockerContext = & $docker context show
    if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve the Docker context.' }
    $dockerHost = & $docker context inspect $dockerContext --format '{{.Endpoints.docker.Host}}'
    if ($LASTEXITCODE -ne 0 -or $dockerHost -notlike 'npipe://*') {
        throw 'The active Docker context must use a local Windows named pipe.'
    }
    if (-not (Test-DockerReady)) {
        Write-StartupLog 'Waiting for Docker Desktop.'
        & $docker desktop start --detach | Out-Host
        if (-not (Wait-UntilReady -Seconds 300 -Probe { Test-DockerReady })) {
            throw 'Docker Desktop did not become ready.'
        }
    }
    $site = Join-Path $logDirectory 'opspilot-v1'
    if (Test-Path -LiteralPath (Join-Path $site 'enabled') -PathType Leaf) {
        if (-not (Test-Path -LiteralPath (Join-Path $site 'site.json') -PathType Leaf)) {
            throw 'OpsPilot deployment settings are missing.'
        }
        Write-StartupLog 'Starting the installed OpsPilot supervisor on 127.0.0.1:5174 with the local SOPilot relay.'
        $env:PYTHONUTF8 = '1'
        $supervisor = Start-Process -FilePath $python -ArgumentList @('-u', 'scripts/opspilot_site.py', 'up') `
            -WorkingDirectory $root -WindowStyle Hidden -PassThru -Wait `
            -RedirectStandardOutput (Join-Path $site 'supervisor.log') `
            -RedirectStandardError (Join-Path $site 'supervisor.err.log')
        if ($supervisor.ExitCode -ne 0) { throw 'OpsPilot supervisor exited. Check the protected supervisor logs.' }
        Write-StartupLog 'OpsPilot supervisor exited cleanly.'
        return
    }
    & $docker --context $dockerContext compose -f $composeFile up -d --no-deps --no-recreate --wait --wait-timeout 90 postgres
    if ($LASTEXITCODE -ne 0) { throw 'The local OpsPilot PostgreSQL container did not become ready.' }
    & $python local_run.py check | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'OpsPilot could not connect to its configured database.' }
    Write-StartupLog 'OpsPilot PostgreSQL is ready.'

    Start-OpsPilotServer -Name 'backend' -Port $backendPort -Check { Test-OpsPilotApi $backendPort }
    Start-OpsPilotServer -Name 'frontend' -Port $frontendPort -Check { Test-OpsPilotFrontend }
    Write-StartupLog "Workbench ready at http://127.0.0.1:$frontendPort/."
} catch {
    Write-StartupLog "Startup failed: $($_.Exception.Message)"
    exit 1
} finally {
    if ($ownsMutex) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
