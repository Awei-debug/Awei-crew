# 用法：pwsh -NoProfile -File <oil-crew>\scripts\run-delegate.ps1 -Runner agy|codex -Workspace <Worktree路径> -PromptFile <提示词文件> [-Mode write|read] [-Session <会话号>] [-GuardMinutes 60] [-Root <工具目录>]
# oil-delegate 用装着的版本，--home 是工具目录下的 oil-delegate，Python 从工具目录的 crew.json 读取，并清掉代理环境变量。
param(
    [Parameter(Mandatory)][ValidateSet('agy', 'codex')][string]$Runner,
    [Parameter(Mandatory)][string]$Workspace,
    [Parameter(Mandatory)][string]$PromptFile,
    [ValidateSet('write', 'read')][string]$Mode = 'write',
    [string]$Session = '',
    [double]$GuardMinutes = 60,
    [string]$Root = (Get-Location).Path
)
$ErrorActionPreference = 'Stop'
if (-not [IO.Path]::IsPathRooted($Root)) { $Root = Join-Path (Get-Location).Path $Root }
$Root = [IO.Path]::GetFullPath($Root)
$crewFile = Join-Path $Root 'crew.json'
if (-not (Test-Path -LiteralPath $crewFile)) {
    [Console]::Error.WriteLine("ERROR 缺少项目配置文件 $crewFile：请先在工具目录创建 crew.json（可用 init.ps1 生成），或用 -Root 指定工具目录")
    exit 2
}
try {
    $crew = Get-Content -LiteralPath $crewFile -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
} catch {
    [Console]::Error.WriteLine("ERROR 无法解析 ${crewFile}：$($_.Exception.Message)")
    exit 2
}
if ($crew -isnot [hashtable]) {
    [Console]::Error.WriteLine("ERROR $crewFile 必须是 JSON 对象")
    exit 2
}
$py = [string]$crew.python
if (-not $py -or -not $py.Trim()) {
    [Console]::Error.WriteLine("ERROR $crewFile 缺少 python 字段")
    exit 2
}
$py = $py.Trim()
if (-not [IO.Path]::IsPathRooted($py) -and ($py.Contains('\') -or $py.Contains('/'))) {
    $py = [IO.Path]::GetFullPath((Join-Path $Root $py))
}
$dlg = Join-Path $env:USERPROFILE '.claude\skills\oil-delegate\scripts\delegate.py'
if (-not (Test-Path -LiteralPath $dlg)) {
    [Console]::Error.WriteLine("ERROR 找不到 oil-delegate 脚本：$dlg")
    exit 2
}
$oh = Join-Path $Root 'oil-delegate'
# 桌面版会给子进程加上这两个代理变量；走那个代理端口时，agy 启动时拉模型列表会超时，启动前去掉。
foreach ($v in 'HTTP_PROXY', 'HTTPS_PROXY') { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
# 显示终端名（T02）：提示词是 tasks\<任务号>\prompts\<名>.md 时叫 <任务号>-<名>-<执行器>，delegate.py 转小写并校验；
# 推不出来就清掉这个变量，照 v1 命名。
if ((Resolve-Path -LiteralPath $PromptFile).Path -match '\\tasks\\([^\\]+)\\prompts\\([^\\]+)\.md$') {
    $env:OIL_DELEGATE_HC_NAME = "$($Matches[1])-$($Matches[2])-$Runner"
} else { Remove-Item Env:OIL_DELEGATE_HC_NAME -ErrorAction SilentlyContinue }
$ws  = (Resolve-Path -LiteralPath $Workspace).Path.TrimEnd('\')
$prompt = Get-Content -LiteralPath $PromptFile -Raw -Encoding utf8

# oil-delegate 自己的超时比守护多 10 分钟，保证守护先触发
$delegateTimeoutSec = [int][Math]::Ceiling(($GuardMinutes + 10.0) * 60.0)
$argv = @('-X', 'utf8', $dlg, '--home', $oh, 'run', '--runner', $Runner, '--mode', $Mode,
          '--workspace', $ws, '--timeout', [string]$delegateTimeoutSec, '--json',
          '--prompt', $prompt)
if ($Session) { $argv += @('--session', $Session) }

# 参数逐个交给 .NET 转义，长中文提示词不经过 PowerShell 的拼接
if (-not ('OilCrew.TrackedProcess' -as [type])) {
    $tpSource = Join-Path $PSScriptRoot 'TrackedProcess.cs'
    Add-Type -TypeDefinition (Get-Content -LiteralPath $tpSource -Raw -Encoding utf8)
}

$pyExe = if ([IO.File]::Exists($py)) { $py } else { (Get-Command -Name $py -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source }
$started = Get-Date
$timeoutMs = [Math]::Max(0, [int][Math]::Round($GuardMinutes * 60.0 * 1000.0))
$tracked = [OilCrew.TrackedProcess]::Start($pyExe, [string[]]$argv, $null, $false)
try {
    "delegate_pid=$($tracked.ProcessId)"
    if ($tracked.Wait($timeoutMs)) {
        $exitCode = $tracked.GetExitCode()
        $tracked.Dispose()
        exit $exitCode
    }

    # 守护触发：只结束本次启动的整棵进程树；按路径匹配或其他无关进程仅列为 not_killed，不动
    "guard_timeout=${GuardMinutes}min"
    $tracked.KillTree(124)
    $tracked.Dispose()
} finally {
    if ($null -ne $tracked) { $tracked.Dispose() }
}

$runners = 'codex.exe', 'node.exe', 'agy.exe', 'python.exe'
function Test-InWs([string]$s) { $s -and $s.IndexOf($ws, [StringComparison]::OrdinalIgnoreCase) -ge 0 }
Get-CimInstance Win32_Process |
    Where-Object {
        $_.ProcessId -ne $PID -and (
            (Test-InWs $_.ExecutablePath) -or
            (($runners -contains $_.Name.ToLower()) -and ((Test-InWs $_.CommandLine) -or $_.CreationDate -ge $started))
        )
    } |
    ForEach-Object { "not_killed pid=$($_.ProcessId) name=$($_.Name) started=$($_.CreationDate)" }
exit 124
