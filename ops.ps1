param(
    [ValidateSet('status', 'check', 'up', 'down')] [string]$Action = 'status',
    [ValidateSet('sopilot', 'docpilot')] [string]$Site
)
$ErrorActionPreference = 'Stop'
$Action = $Action.ToLowerInvariant()
# 查看和校验可以遍历两个站点，启停必须明确指定一个，避免误操作另一套服务。
if (!$Site -and $Action -in 'up', 'down') {
    throw "请指定一个站点，例如 .\ops.ps1 $Action sopilot 或 .\ops.ps1 $Action docpilot"
}

$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$sites = if ($Site) { $Site.ToLowerInvariant() } else { 'sopilot', 'docpilot' }
foreach ($name in $sites) {
    $local = $name -eq 'sopilot'
    $runtime = if ($local) { 'tmp\opspilot-v1' } else { 'tmp\opspilot-docpilot' }
    $homeDir = Join-Path $PSScriptRoot $runtime
    $launcher = if ($local) { Join-Path $PSScriptRoot 'scripts\opspilot_site.py' } else { Join-Path $homeDir 'workbench.py' }
    $marker = if ($local) { Join-Path $homeDir 'enabled' } else { $launcher }
    if (!(Test-Path -LiteralPath $marker -PathType Leaf)) {
        if ($Site) { throw "[$name] 未安装，请先核对本机部署。" }
        Write-Output "[$name] 未安装"
        continue
    }

    if ($Action -in 'status', 'up') {
        $path = Join-Path $homeDir 'status.json'
        $state = if (Test-Path -LiteralPath $path) {
            Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
        }
        # 与 opspilot.py 的 state() 保持一致。心跳有效时，即使是 degraded 也由原进程负责恢复。
        $age = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $state.heartbeat
        $status = if (!$state) { '尚未启动' } elseif ($age -ge 20) { '心跳已过期' } else { $state.status }
        if ($Action -eq 'status' -or $status -in 'ready', 'starting', 'degraded') {
            $url = if ($state.web) { "http://127.0.0.1:$($state.web)/" }
            Write-Output "[$name] $status $url"
            continue
        }
    }

    # SOPilot 复用登录任务来等待 Docker 就绪。DocPilot 由自己的启动器管理工作台和 SSH 隧道。
    if ($local -and $Action -eq 'up') {
        $task = Get-ScheduledTask -TaskName 'OpsPilot Local Startup'
        if ($task.State -eq 'Running') {
            Write-Output "[$name] 登录任务正在运行，请检查 tmp\opspilot-startup.log"
        } else {
            Start-ScheduledTask -InputObject $task
            Write-Output "[$name] 已请求启动，请用 .\ops.ps1 确认就绪状态。"
        }
        continue
    }
    Write-Output "[$name] $Action"
    & $python $launcher $Action
    if ($LASTEXITCODE -ne 0) { throw "[$name] 执行 $Action 失败。" }
}
