param(
    [Parameter(Mandatory)]
    [string]$SshConfig,

    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]*$')]
    [string]$SshHost = 'migration-tokyo',

    [ValidateRange(1024, 65535)]
    [int]$LocalPort = 19090
)

$ErrorActionPreference = 'Stop'
$ssh = (Get-Command ssh.exe).Source
$config = (Resolve-Path -LiteralPath $SshConfig).Path
$connection = @('-F', $config, '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
    '-o', 'UpdateHostKeys=no', '-o', 'AddKeysToAgent=no', '-o', 'PermitLocalCommand=no',
    '-o', 'RemoteCommand=none', '-o', 'ConnectTimeout=8')

$effective = @(& $ssh -G @connection $SshHost)
if ($LASTEXITCODE -ne 0 -or $effective -match '^(localforward|remoteforward|dynamicforward) ') {
    throw '请使用未预设转发的东京 SSH 主机配置。'
}
if (Get-NetTCPConnection -State Listen -LocalPort $LocalPort -ErrorAction SilentlyContinue) {
    throw "本机 $LocalPort 已有监听进程。"
}

$inspect = 'docker inspect --type container --format "{{json .NetworkSettings.Networks}}" tokyo-alert-evaluator-prometheus-1'
$networkMetadata = & $ssh -n @connection $SshHost $inspect
if ($LASTEXITCODE -ne 0) { throw '无法读取东京 Prometheus 容器的网络登记。' }
$address = ($networkMetadata | ConvertFrom-Json).'enterprise-cloud-lab_default'.IPAddress
if ($address -notmatch '^\d{1,3}(\.\d{1,3}){3}$') {
    throw '东京 Prometheus 容器未在知识库网络登记 IPv4 地址。'
}

$logs = Join-Path (Split-Path -Parent $PSScriptRoot) 'output/tokyo-observability'
New-Item -ItemType Directory -Path $logs -Force | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$stderr = Join-Path $logs "prometheus-tunnel-$stamp.stderr.log"
$connection[1] = '"' + $config + '"'
$forward = '127.0.0.1:{0}:{1}:9090' -f $LocalPort, $address
$argsForTunnel = $connection + @('-N', '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=30',
    '-o', 'ServerAliveCountMax=3', '-L', $forward, $SshHost)
$tunnel = Start-Process -FilePath $ssh -ArgumentList $argsForTunnel -WindowStyle Hidden -PassThru `
    -RedirectStandardError $stderr -RedirectStandardOutput (Join-Path $logs "prometheus-tunnel-$stamp.stdout.log")

$base = "http://127.0.0.1:$LocalPort"
for ($attempt = 0; $attempt -lt 15 -and -not $tunnel.HasExited; $attempt++) {
    try { $report = Invoke-RestMethod -Uri "$base/api/v1/targets?state=active" -TimeoutSec 2 } catch { $report = $null }
    if ($report.status -eq 'success' -and $report.data.activeTargets) {
        [pscustomobject]@{ Url = $base; TunnelPid = $tunnel.Id; Targets = $report.data.activeTargets.Count }
        return
    }
    Start-Sleep -Milliseconds 400
}
if (-not $tunnel.HasExited) { Stop-Process -Id $tunnel.Id }
throw "东京 Prometheus 查询入口未就绪。SSH 日志 $stderr"
