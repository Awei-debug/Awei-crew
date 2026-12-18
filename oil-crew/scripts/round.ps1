# 按轮次串起 task.ps1 的现有子命令，出错就停，重跑从没做完的那一步接着走。
# 用法：pwsh -NoProfile -File <oil-crew>\scripts\round.ps1 review|dev -Task <任务号> -Round <轮次> [-Root <工具目录>] [参数]
#   review  快照 r<N> → 生成提示词并派发审查（r1-review 开新会话，r<N>-rereview 续接）→ 跑测试 r<N> → 等审查交回并收集
#   dev     生成提示词并派发开发（r1-dev 可用 -ResumeFrom，r<N>-fix 续接且必传 -Items）；派完即结束，不等待
# 输出最后一行：
#   ROUND_DISPATCHED <卡> <名字> dispatch=…（已派发 / 早就派过），退出码 0
#   ROUND_DONE <卡> r<N> test=… review=…（测试干净通过且审查收集成功退出码 0；否则 1；NEEDS_CHANGES 不算失败）
#   ROUND_STOPPED <卡> r<N> <停在哪一步>：<原因>，退出码 1 或 2
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('review', 'dev')][string]$Command,
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]*$')][string]$Task,
    [Parameter(Mandatory)][ValidateRange(1, 999)][int]$Round,
    [string]$Root = (Get-Location).Path,
    [string]$Repo = '',
    [string]$Orca = $(if ($env:ORCA_CLI_COMMAND) { $env:ORCA_CLI_COMMAND } else { 'orca' }),
    [ValidateSet('', 'agy', 'codex')][string]$Runner = '',
    [ValidateNotNullOrEmpty()][string]$Model,
    [ValidateSet('low', 'medium', 'high', 'xhigh', 'max')][string]$Effort,
    [string]$Extra = '',
    [string]$Ids = '',
    [string]$Items = '',
    [ValidatePattern('^$|^[A-Za-z0-9][A-Za-z0-9._-]*$')][string]$ResumeFrom = '',
    [switch]$Force,
    [ValidateRange(0, 10080)][double]$WaitMinutes = 30,
    [ValidateRange(0.05, 600)][double]$PollSeconds = 15
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

$origCwd = (Get-Location).Path
function Resolve-Abs([string]$PathValue, [string]$BaseDir) {
    if ([IO.Path]::IsPathRooted($PathValue)) { return [IO.Path]::GetFullPath($PathValue) }
    [IO.Path]::GetFullPath((Join-Path $BaseDir $PathValue))
}

$Root = Resolve-Abs $Root $origCwd
$taskPs1 = Join-Path $PSScriptRoot 'task.ps1'
$dir = Join-Path $Root "tasks\$Task"
$wt = Join-Path $Root "wt\$Task"
$stateFile = Join-Path $dir 'state.json'
$roundLockFile = Join-Path $dir 'round.lock'
$roundTag = "r$Round"
$effectiveRunner = if ($Runner) { $Runner } elseif ($Command -eq 'review') { 'codex' } else { 'agy' }
$role = if ($Command -eq 'review') { 'review' } else { 'dev' }
$stepName = if ($Command -eq 'review') {
    if ($Round -eq 1) { 'r1-review' } else { "r${Round}-rereview" }
} else {
    if ($Round -eq 1) { 'r1-dev' } else { "r${Round}-fix" }
}
$template = if ($Command -eq 'review') {
    if ($Round -eq 1) { 'review' } else { 'rereview' }
} else {
    if ($Round -eq 1) { 'dev' } else { 'fix' }
}
$useResume = ($Round -ge 2)

function Get-DictField($Dict, [string]$Key, [string]$Default = '') {
    if ($Dict -is [System.Collections.IDictionary] -and $Dict.Contains($Key) -and $null -ne $Dict[$Key]) {
        return [string]$Dict[$Key]
    }
    $Default
}

function Get-RootException([System.Exception]$Ex) {
    if ($Ex -is [System.Management.Automation.MethodInvocationException] -and $null -ne $Ex.InnerException) {
        return $Ex.InnerException
    }
    $Ex
}

function ConvertTo-UtcDateTime([object]$Value) {
    if ($null -eq $Value) { return $null }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime() }
    if ($Value -is [datetimeoffset]) { return $Value.UtcDateTime }
    if ($Value -is [byte] -or $Value -is [sbyte] -or $Value -is [int16] -or $Value -is [uint16] -or
        $Value -is [int32] -or $Value -is [uint32] -or $Value -is [int64] -or $Value -is [uint64] -or
        $Value -is [single] -or $Value -is [double] -or $Value -is [decimal]) {
        $num = [double]$Value
        if ([double]::IsNaN($num) -or [double]::IsInfinity($num)) { return $null }
        $epoch = [datetime]::new(1970, 1, 1, 0, 0, 0, [DateTimeKind]::Utc)
        try {
            if ([Math]::Abs($num) -ge 1e11) { return $epoch.AddMilliseconds($num) }
            return $epoch.AddSeconds($num)
        } catch { return $null }
    }
    $text = ([string]$Value).Trim()
    if (-not $text) { return $null }
    $parsedNum = 0.0
    if ($text -match '^-?\d+(?:\.\d+)?$' -and [double]::TryParse($text, [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$parsedNum)) {
        $epoch = [datetime]::new(1970, 1, 1, 0, 0, 0, [DateTimeKind]::Utc)
        try {
            if ([Math]::Abs($parsedNum) -ge 1e11) { return $epoch.AddMilliseconds($parsedNum) }
            return $epoch.AddSeconds($parsedNum)
        } catch { return $null }
    }
    $dto = [datetimeoffset]::MinValue
    if ([datetimeoffset]::TryParse($text, [System.Globalization.CultureInfo]::InvariantCulture,
        [System.Globalization.DateTimeStyles]::AssumeUniversal -bor [System.Globalization.DateTimeStyles]::AdjustToUniversal, [ref]$dto)) {
        return $dto.UtcDateTime
    }
    $null
}

function Read-StateReadOnly([string]$Path) {
    $maxRetries = 5
    for ($attempt = 0; $attempt -le $maxRetries; $attempt++) {
        try {
            $fs = [System.IO.FileStream]::new(
                $Path,
                [System.IO.FileMode]::Open,
                [System.IO.FileAccess]::Read,
                ([System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete)
            )
            try {
                $sr = [System.IO.StreamReader]::new($fs, [System.Text.UTF8Encoding]::new($false), $true)
                try {
                    $raw = $sr.ReadToEnd()
                } finally {
                    $sr.Dispose()
                }
            } finally {
                $fs.Dispose()
            }
            return ($raw | ConvertFrom-Json -AsHashtable)
        } catch {
            $ex = Get-RootException $_.Exception
            $retryable = ($ex -is [System.IO.IOException] -and $ex -isnot [System.IO.FileNotFoundException] -and $ex -isnot [System.IO.DirectoryNotFoundException]) -or ($ex -is [System.UnauthorizedAccessException])
            if (-not $retryable -or $attempt -eq $maxRetries) { throw }
            [System.Threading.Thread]::Sleep(10)
        }
    }
}

function Acquire-RoundLock([string]$LockPath) {
    try {
        return [System.IO.File]::Open(
            $LockPath,
            [System.IO.FileMode]::OpenOrCreate,
            [System.IO.FileAccess]::ReadWrite,
            [System.IO.FileShare]::None
        )
    } catch {
        $ex = Get-RootException $_.Exception
        $isContention = ($ex -is [System.IO.IOException]) -and ($ex.HResult -eq -2147024864 -or $ex.HResult -eq -2147024863)
        if ($isContention) { return $null }
        throw
    }
}

function Invoke-Git([string[]]$GitArgs) {
    $ErrorActionPreference = 'Continue'
    $out = & git -c core.quotepath=false --no-optional-locks @GitArgs 2>&1
    $code = $LASTEXITCODE
    if ($code -ne 0) { throw "git $($GitArgs -join ' ') 失败（退出码 $code）：$((@($out) | ForEach-Object { "$_" }) -join ' / ')" }
    @($out | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] } | ForEach-Object { "$_" } | Where-Object { $_ -ne '' })
}

function Get-CommitTree([string]$RepoPath, [string]$Rev) {
    if (-not $RepoPath -or -not $Rev) { return '' }
    try {
        $t = @(Invoke-Git @('-C', $RepoPath, 'rev-parse', "$Rev^{tree}"))
        if ($t.Count -and $t[0]) { return ([string]$t[0]).Trim() }
    } catch { }
    ''
}

function Get-AllRunEntries($State) {
    $items = [System.Collections.Generic.List[object]]::new()
    $seq = 0
    if ($State -is [System.Collections.IDictionary]) {
        if ($State.Contains('orca') -and $State.orca -is [System.Collections.IDictionary] -and
            $State.orca.Contains('runs') -and $State.orca.runs -is [System.Collections.IDictionary]) {
            foreach ($k in $State.orca.runs.Keys) {
                $v = $State.orca.runs[$k]
                if ($v -is [System.Collections.IDictionary]) {
                    $items.Add([pscustomobject]@{ Name = [string]$k; Source = 'orca'; Run = $v; Seq = $seq })
                    $seq++
                }
            }
        }
        if ($State.Contains('runs') -and $State.runs -is [System.Collections.IDictionary]) {
            foreach ($k in $State.runs.Keys) {
                $v = $State.runs[$k]
                if ($v -is [System.Collections.IDictionary]) {
                    $items.Add([pscustomobject]@{ Name = [string]$k; Source = 'run'; Run = $v; Seq = $seq })
                    $seq++
                }
            }
        }
    }
    $items
}

function Get-RoleEntryInfo($State, [string]$TargetRole) {
    $best = $null
    $bestTicks = [long]-1
    $bestSeq = -1
    $invalidNames = [System.Collections.Generic.List[string]]::new()
    foreach ($item in (Get-AllRunEntries $State)) {
        $r = $item.Run
        $rnr = Get-DictField $r 'runner' ''
        $explicitRole = (Get-DictField $r 'role' '').ToLowerInvariant()
        $entryRole = if ($explicitRole) { $explicitRole } elseif ($rnr -eq 'codex') { 'review' } else { 'dev' }
        if ($entryRole -ne $TargetRole) { continue }
        $startedDt = ConvertTo-UtcDateTime $(if ($r.Contains('started')) { $r['started'] } else { $null })
        if ($null -eq $startedDt) {
            if ($invalidNames -notcontains $item.Name) { $invalidNames.Add($item.Name) }
            continue
        }
        $ticks = $startedDt.Ticks
        if ($ticks -gt $bestTicks -or ($ticks -eq $bestTicks -and $item.Seq -gt $bestSeq)) {
            $best = $item
            $bestTicks = $ticks
            $bestSeq = $item.Seq
        }
    }
    [pscustomobject]@{ Latest = $best; InvalidNames = @($invalidNames) }
}

function Find-ExactRunEntry($State, [string]$TargetName) {
    foreach ($item in (Get-AllRunEntries $State)) {
        if ($item.Name -ceq $TargetName) { return $item }
    }
    $null
}

function Test-EntryCollected($Run) {
    ((Get-DictField $Run 'ended' '') -ne '') -or
    ((Get-DictField $Run 'check' '') -ne '') -or
    ((Get-DictField $Run 'outcome' '') -ne '')
}

function Invoke-Task([hashtable]$TaskParams) {
    $global:LASTEXITCODE = 0
    try {
        $out = @(& $taskPs1 @TaskParams | ForEach-Object { "$_" })
        $code = [int]$LASTEXITCODE
        return [pscustomobject]@{ Code = $code; Lines = $out }
    } catch {
        return [pscustomobject]@{ Code = 2; Lines = @("ERROR $($_.Exception.Message)") }
    }
}

function Get-StatusTests {
    $sParams = @{ Command = 'status'; Task = $Task; Root = $Root }
    if ($Repo) { $sParams.Repo = $Repo }
    $sRes = Invoke-Task $sParams
    if ($sRes.Code -ne 0) {
        return [pscustomobject]@{ Ok = $false; Code = $sRes.Code; Lines = $sRes.Lines; Tests = @() }
    }
    $tests = [System.Collections.Generic.List[object]]::new()
    foreach ($ln in $sRes.Lines) {
        if ($ln -match '^TEST (?<name>\S+) passed=(?<passed>\S+) seconds=(?<sec>\S+) ended=(?<ended>\S+) state=(?<state>\S+)(?<clean> clean=false(?:\([^|]*\))?)? \| (?<sum>.*)$') {
            $tests.Add([pscustomobject]@{
                Name    = $Matches['name']
                State   = $Matches['state']
                IsDirty = [bool]$Matches['clean']
                Line    = $ln
            })
        }
    }
    [pscustomobject]@{ Ok = $true; Code = 0; Lines = $sRes.Lines; Tests = @($tests) }
}

function Get-NextTestName([string]$BaseName, [object[]]$ExistingTests, [string]$TaskDir) {
    $used = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($te in $ExistingTests) { $null = $used.Add([string]$te.Name) }
    $cand = $BaseName
    $idx = 2
    while ($used.Contains($cand) -or (Test-Path -LiteralPath (Join-Path $TaskDir "logs\$cand.log"))) {
        $cand = "${BaseName}-${idx}"
        $idx++
    }
    $cand
}

function Format-CollectFailedSummary($RunEntry, [string]$FallbackLine = '') {
    $oShow = if ($null -ne $RunEntry) { (Get-DictField $RunEntry 'outcome' '').Trim() } else { '' }
    if (-not $oShow -and $FallbackLine -match '\boutcome=(\S+)') { $oShow = $Matches[1] }
    if (-not $oShow) { $oShow = '-' }
    $cShow = if ($null -ne $RunEntry) { (Get-DictField $RunEntry 'check' '').Trim() } else { '' }
    if (-not $cShow) { $cShow = '-' }
    "COLLECT_FAILED(outcome=$oShow,check=$cShow)"
}

function Set-Stop([string]$Step, [string]$Reason, [int]$Code) {
    "ROUND_STOPPED $Task $roundTag ${Step}：$Reason"
    $script:exitCode = if ($Code -eq 1 -or $Code -eq 2) { $Code } else { 1 }
}

function Emit-Lines([string[]]$Lines) {
    foreach ($ln in $Lines) { $ln }
}

$lockHandle = $null
$script:exitCode = 1
try {
    if ($ResumeFrom -and -not ($Command -eq 'dev' -and $Round -eq 1)) {
        Set-Stop '参数' '-ResumeFrom 只用于 dev 第 1 轮；去掉 -ResumeFrom 后重跑' 2
    } elseif (-not (Test-Path -LiteralPath $stateFile -PathType Leaf)) {
        Set-Stop '状态' "没有 ${stateFile}；先运行 task.ps1 start -Task $Task 后重跑" 2
    } else {
        $lockHandle = Acquire-RoundLock $roundLockFile
        if ($null -eq $lockHandle) {
            Set-Stop '锁' "已有另一个 round.ps1 正在运行（$roundLockFile）；等它结束或停掉它后再重跑" 2
        } else {
            # 先查是否有测试正在跑（在快照和派发之前）
            $st = Get-StatusTests
            if (-not $st.Ok) {
                Emit-Lines $st.Lines
                Set-Stop '读取状态' "status 失败（退出码 $($st.Code)）；修复后重跑本命令" $st.Code
            } else {
                $runningTest = $st.Tests | Where-Object { $_.State -eq '运行中' } | Select-Object -First 1
                if ($null -ne $runningTest) {
                    Set-Stop '测试运行中' "测试 $($runningTest.Name) 正在运行；等它结束后再重跑本命令" 1
                } else {
                    $state = Read-StateReadOnly $stateFile
                    $headSha = ''
                    $headTree = ''
                    $dirtyLines = @()
                    $proceed = $true
                    if ($Command -eq 'review' -or $Command -eq 'dev') {
                        if (-not (Test-Path -LiteralPath $wt -PathType Container)) {
                            Set-Stop '工作树' "找不到工作树 $wt；确认任务状态后再重跑" 2
                            $proceed = $false
                        } else {
                            $headSha = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD'))[0]
                            $headTree = Get-CommitTree $wt $headSha
                            if ($Command -eq 'review') {
                                $dirtyLines = @(Invoke-Git @('-C', $wt, 'status', '--porcelain', '--untracked-files=all'))
                            }
                        }
                    }

                    $snapsDidRun = $false

                    # 1. 快照（仅 review）
                    if ($proceed -and $Command -eq 'review') {
                        $snaps = if ($state.Contains('snapshots') -and $null -ne $state.snapshots) { @($state.snapshots) } else { @() }
                        $matchSnap = @($snaps | Where-Object { (Get-DictField $_ 'name' '') -ceq $roundTag }) | Select-Object -Last 1
                        if ($null -ne $matchSnap) {
                            $snapSha = Get-DictField $matchSnap 'sha' ''
                            if ($snapSha -and $headSha -ceq $snapSha -and $dirtyLines.Count -eq 0) {
                                $shortSha = $snapSha.Substring(0, [Math]::Min(7, $snapSha.Length))
                                "SKIP_SNAPSHOT $roundTag（HEAD 在 $shortSha 上，工作树干净）"
                            } else {
                                $sShort = if ($snapSha) { $snapSha.Substring(0, [Math]::Min(7, $snapSha.Length)) } else { '-' }
                                $hShort = if ($headSha) { $headSha.Substring(0, [Math]::Min(7, $headSha.Length)) } else { '-' }
                                Set-Stop '快照' "快照 $roundTag 已存在，但 HEAD 或工作树已变化（snapshot=$sShort head=$hShort dirty=$($dirtyLines.Count)）；核实后处理工作树或换新轮次再重跑" 1
                                $proceed = $false
                            }
                        } else {
                            $devInfo = Get-RoleEntryInfo $state 'dev'
                            if ($devInfo.InvalidNames.Count -gt 0) {
                                Set-Stop '快照' "开发记录 $($devInfo.InvalidNames -join ', ') 缺少或无法解析 started 时间戳；核实 state.json 后再重跑" 1
                                $proceed = $false
                            } elseif ($null -eq $devInfo.Latest) {
                                if ($Force) {
                                    Set-Stop '快照' "state.json 里没有开发派发记录；核实后手工运行 task.ps1 snapshot -Task $Task -Name $roundTag -Force，再重跑本命令" 1
                                    $proceed = $false
                                }
                            } else {
                                $dObj = $devInfo.Latest.Run
                                $dName = $devInfo.Latest.Name
                                $dCollected = Test-EntryCollected $dObj
                                $dCollOk = $dObj.Contains('collected_ok') -and $dObj['collected_ok'] -eq $true
                                $dChk = Get-DictField $dObj 'check' ''
                                $dOut = Get-DictField $dObj 'outcome' ''
                                $dOutOk = ($devInfo.Latest.Source -ne 'orca') -or ($dOut -ceq 'succeeded')
                                if (-not $dCollected) {
                                    $todo = if ($devInfo.Latest.Source -eq 'orca') {
                                        "先运行 task.ps1 collect -Task $Task -Name $dName（COLLECT_PENDING 说明开发还没交回，等交回再收），通过后重跑本命令"
                                    } else {
                                        '它不经 Orca，等那条 run 命令自己结束后重跑本命令'
                                    }
                                    Set-Stop '快照' "最后一次开发派发 $dName 还没收集；$todo" 1
                                    $proceed = $false
                                } elseif (-not $dCollOk -or ($dChk -cne 'CHECK_OK') -or -not $dOutOk) {
                                    $oShow = if ($dOut) { $dOut } else { '-' }
                                    $cShow = if ($dChk) { $dChk } else { '-' }
                                    $okShow = if ($dObj.Contains('collected_ok')) { [string]$dObj['collected_ok'] } else { '-' }
                                    Set-Stop '快照' "最后一次开发派发 $dName 收集未通过（outcome=$oShow check=$cShow collected_ok=$okShow）；先按 checks\$dName.txt 和 logs\ 下同名文件里的原因处理，Orca 派发的处理后同名重跑 collect 复查；核实改动确实该保留时，才手工运行 task.ps1 snapshot -Task $Task -Name $roundTag -Force，再重跑本命令" 1
                                    $proceed = $false
                                }
                            }
                            if ($proceed) {
                                $snapParams = @{ Command = 'snapshot'; Task = $Task; Name = $roundTag; Root = $Root }
                                if ($Repo) { $snapParams.Repo = $Repo }
                                if ($Force) { $snapParams.Force = $true }
                                $snapRes = Invoke-Task $snapParams
                                Emit-Lines $snapRes.Lines
                                if ($snapRes.Code -ne 0) {
                                    Set-Stop '快照' "snapshot 失败（退出码 $($snapRes.Code)）；处理后重跑本命令" $snapRes.Code
                                    $proceed = $false
                                } else {
                                    $snapsDidRun = $true
                                    $state = Read-StateReadOnly $stateFile
                                    $headSha = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD'))[0]
                                    $headTree = Get-CommitTree $wt $headSha
                                }
                            }
                        }
                    }

                    # 2. 生成提示词并派发
                    $skipDispatch = $false
                    $promptFile = Join-Path $dir "prompts\$stepName.md"
                    $receiptFile = Join-Path $dir "logs\$stepName.dispatch.json"
                    if ($proceed) {
                        if ($Command -eq 'review') {
                            $revInfo = Get-RoleEntryInfo $state 'review'
                            if ($revInfo.InvalidNames.Count -gt 0) {
                                Set-Stop '派发' "审查记录 $($revInfo.InvalidNames -join ', ') 缺少或无法解析 started 时间戳；补上 started 后再重跑" 1
                                $proceed = $false
                            } else {
                                $latestRev = $revInfo.Latest
                                $latestOnCurrent = $false
                                if ($null -ne $latestRev) {
                                    $rTree = (Get-DictField $latestRev.Run 'tree' '').Trim()
                                    if (-not $rTree) {
                                        $rHead = (Get-DictField $latestRev.Run 'head' '').Trim()
                                        if ($rHead) { $rTree = Get-CommitTree $wt $rHead }
                                    }
                                    if (-not $rTree) {
                                        Set-Stop '派发' "最晚的审查记录 $($latestRev.Name) 缺少 tree 且 head 无法解析；核实 state.json 后再重跑" 1
                                        $proceed = $false
                                    } elseif ($headTree -and $rTree -ceq $headTree) {
                                        $latestOnCurrent = $true
                                    }
                                }
                                if ($proceed) {
                                    if ($latestOnCurrent) {
                                        if ($latestRev.Name -ceq $stepName) {
                                            if ($latestRev.Source -ne 'orca') {
                                                Set-Stop '派发' "$stepName 是非 Orca 派发（source=run）；请手工处理" 1
                                                $proceed = $false
                                            } else {
                                                "SKIP_DISPATCH $stepName（当前快照上已派发：dispatch=$(Get-DictField $latestRev.Run 'dispatch' '-')）"
                                                $skipDispatch = $true
                                            }
                                        } else {
                                            Set-Stop '派发' "当前快照上最晚派发的审查是 $($latestRev.Name)（不是 $stepName），后面由主控手工收集" 1
                                            $proceed = $false
                                        }
                                    } else {
                                        $sameName = Find-ExactRunEntry $state $stepName
                                        if ($null -ne $sameName) {
                                            Set-Stop '派发' "state.json 里已有 $stepName 的派发记录，但不在当前快照上；核实后手工处理" 1
                                            $proceed = $false
                                        } else {
                                            $leftovers = @()
                                            if (Test-Path -LiteralPath $promptFile) { $leftovers += $promptFile }
                                            if (Test-Path -LiteralPath $receiptFile) { $leftovers += $receiptFile }
                                            if ($leftovers.Count -gt 0) {
                                                Set-Stop '派发' "state.json 里没有 $stepName 的派发记录，但已存在 $($leftovers -join '、')；上次可能已派出。请到 Orca 核实：已派就按 references/tools.md 的 STATE_WRITE_FAILED 补记录；未派就把留下的文件改名，再重跑本命令" 1
                                                $proceed = $false
                                            }
                                        }
                                    }
                                }
                            }
                        } else {
                            $devInfo = Get-RoleEntryInfo $state 'dev'
                            if ($devInfo.InvalidNames.Count -gt 0) {
                                Set-Stop '派发' "开发记录 $($devInfo.InvalidNames -join ', ') 缺少或无法解析 started 时间戳；补上 started 后再重跑" 1
                                $proceed = $false
                            } else {
                                $latestDev = $devInfo.Latest
                                $latestOnCurrent = $false
                                if ($null -ne $latestDev) {
                                    $dHead = (Get-DictField $latestDev.Run 'head' '').Trim()
                                    $dTree = (Get-DictField $latestDev.Run 'tree' '').Trim()
                                    if ($dHead) {
                                        $latestOnCurrent = ($headSha -and $dHead -ceq $headSha)
                                    } elseif ($dTree) {
                                        $latestOnCurrent = ($headTree -and $dTree -ceq $headTree)
                                    }
                                }
                                if ($latestOnCurrent -and $latestDev.Name -cne $stepName) {
                                    Set-Stop '派发' "当前 HEAD 上最晚派发的开发是 $($latestDev.Name)（不是 $stepName），后面由主控手工收集" 1
                                    $proceed = $false
                                } else {
                                    $sameName = Find-ExactRunEntry $state $stepName
                                    if ($null -ne $sameName) {
                                        if ($sameName.Source -ne 'orca') {
                                            Set-Stop '派发' "$stepName 是非 Orca 派发（source=run）；请手工处理" 1
                                            $proceed = $false
                                        } else {
                                            "ROUND_DISPATCHED $Task $stepName dispatch=$(Get-DictField $sameName.Run 'dispatch' '-')（早就派过）"
                                            $script:exitCode = 0
                                            $proceed = $false
                                        }
                                    } else {
                                        $leftovers = @()
                                        if (Test-Path -LiteralPath $promptFile) { $leftovers += $promptFile }
                                        if (Test-Path -LiteralPath $receiptFile) { $leftovers += $receiptFile }
                                        if ($leftovers.Count -gt 0) {
                                            Set-Stop '派发' "state.json 里没有 $stepName 的派发记录，但已存在 $($leftovers -join '、')；上次可能已派出。请到 Orca 核实：已派就按 references/tools.md 的 STATE_WRITE_FAILED 补记录；未派就把留下的文件改名，再重跑本命令" 1
                                            $proceed = $false
                                        }
                                    }
                                }
                            }
                        }
                    }

                    if ($proceed -and -not $skipDispatch) {
                        $pParams = @{
                            Command  = 'prompt'
                            Task     = $Task
                            Root     = $Root
                            Template = $template
                            Name     = $stepName
                        }
                        if ($Repo) { $pParams.Repo = $Repo }
                        if ($Round -ge 2) { $pParams.Round = [string]$Round }
                        if ($Ids) { $pParams.Ids = $Ids }
                        if ($Items) { $pParams.Items = $Items }
                        if ($PSBoundParameters.ContainsKey('Extra')) { $pParams.Extra = $Extra }
                        $pRes = Invoke-Task $pParams
                        Emit-Lines $pRes.Lines
                        if ($pRes.Code -ne 0) {
                            Set-Stop '提示词' "prompt 失败（退出码 $($pRes.Code)）；处理后重跑本命令" $pRes.Code
                            $proceed = $false
                        }
                    }

                    if ($proceed -and -not $skipDispatch) {
                        $dParams = @{
                            Command = 'dispatch'
                            Task    = $Task
                            Root    = $Root
                            Orca    = $Orca
                            Runner  = $effectiveRunner
                            Role    = $role
                            Name    = $stepName
                        }
                        if ($Repo) { $dParams.Repo = $Repo }
                        if ($PSBoundParameters.ContainsKey('Model')) { $dParams.Model = $Model }
                        if ($PSBoundParameters.ContainsKey('Effort')) { $dParams.Effort = $Effort }
                        if ($useResume) {
                            $dParams.Resume = $true
                        } elseif ($Command -eq 'dev' -and $Round -eq 1 -and $ResumeFrom) {
                            $dParams.ResumeFrom = $ResumeFrom
                        }
                        $dRes = Invoke-Task $dParams
                        $dLines = if ($Command -eq 'review') {
                            @($dRes.Lines | Where-Object { $_ -notmatch '^下一步：结束本轮，等 Orca 唤醒后运行 collect\b' })
                        } else {
                            $dRes.Lines
                        }
                        Emit-Lines $dLines
                        if ($dRes.Code -ne 0) {
                            Set-Stop '派发' "dispatch 失败（退出码 $($dRes.Code)）；处理后重跑本命令" $dRes.Code
                            $proceed = $false
                        } elseif ($Command -eq 'dev') {
                            $dispLine = @($dRes.Lines | Where-Object { $_ -match '^DISPATCHED\s' } | Select-Object -First 1)
                            $dispId = if ($dispLine.Count -and $dispLine[0] -match '\bdispatch=(\S+)') { $Matches[1] } else { '-' }
                            "ROUND_DISPATCHED $Task $stepName dispatch=$dispId（已派发）"
                            $script:exitCode = 0
                            $proceed = $false
                        }
                    }

                    # 3. 跑测试（仅 review）
                    $testOk = $false
                    $testSummary = ''
                    if ($proceed -and $Command -eq 'review') {
                        if ($snapsDidRun) {
                            $st = Get-StatusTests
                            if (-not $st.Ok) {
                                Emit-Lines $st.Lines
                                Set-Stop '读取状态' "status 失败（退出码 $($st.Code)）；修复后重跑本命令" $st.Code
                                $proceed = $false
                            }
                        }
                    }
                    if ($proceed -and $Command -eq 'review') {
                        $cleanPass = $st.Tests | Where-Object { $_.State -eq '通过' -and -not $_.IsDirty } | Select-Object -First 1
                        $badCurrent = $st.Tests | Where-Object { $_.State -in @('失败', '超时') -or ($_.State -eq '通过' -and $_.IsDirty) } | Select-Object -First 1
                        if ($null -ne $cleanPass) {
                            $testOk = $true
                            $testSummary = "passed($($cleanPass.Name))"
                            "SKIP_TEST $roundTag（已有干净通过的测试记录 $($cleanPass.Name)）"
                        } elseif ($null -ne $badCurrent) {
                            $testOk = $false
                            $tag = if ($badCurrent.State -eq '超时') { 'timeout' } elseif ($badCurrent.IsDirty) { 'dirty' } else { 'failed' }
                            $testSummary = "$tag($($badCurrent.Name))"
                            $nextName = Get-NextTestName $roundTag $st.Tests $dir
                            "NOTE 已有未通过或不干净的测试记录 $($badCurrent.Name)（state=$($badCurrent.State)$(if ($badCurrent.IsDirty) { ' clean=false' })），不自动重跑；手工复测可用 -Name $nextName"
                        } else {
                            $testName = Get-NextTestName $roundTag $st.Tests $dir
                            $tParams = @{ Command = 'test'; Task = $Task; Name = $testName; Root = $Root }
                            if ($Repo) { $tParams.Repo = $Repo }
                            $tRes = Invoke-Task $tParams
                            Emit-Lines $tRes.Lines
                            $stAfter = Get-StatusTests
                            if (-not $stAfter.Ok) {
                                Emit-Lines $stAfter.Lines
                                Set-Stop '读取状态' "测试后读取 status 失败（退出码 $($stAfter.Code)）；修复后重跑本命令" $stAfter.Code
                                $proceed = $false
                            } else {
                                $postEntry = $stAfter.Tests | Where-Object { $_.Name -ceq $testName } | Select-Object -First 1
                                if ($tRes.Code -eq 2 -or $null -eq $postEntry -or $postEntry.State -notin @('通过', '失败', '超时')) {
                                    $errCode = if ($tRes.Code -ne 0) { $tRes.Code } else { 1 }
                                    Set-Stop '测试' "test 未留下有效结果（退出码 $($tRes.Code)）；修复后重跑本命令（暂不收集审查）" $errCode
                                    $proceed = $false
                                } elseif ($postEntry.State -eq '通过' -and -not $postEntry.IsDirty) {
                                    $testOk = $true
                                    $testSummary = "passed($testName)"
                                } else {
                                    $testOk = $false
                                    $tag = if ($postEntry.State -eq '超时') { 'timeout' } elseif ($postEntry.IsDirty) { 'dirty' } else { 'failed' }
                                    $testSummary = "$tag($testName)"
                                    $nextName = Get-NextTestName $roundTag $stAfter.Tests $dir
                                    "NOTE 测试未干净通过（$testSummary），不自动重跑；手工复测可用 -Name $nextName"
                                }
                            }
                        }
                    }

                    # 4. 等审查交回并收集（仅 review）
                    $reviewOk = $false
                    $reviewSummary = ''
                    if ($proceed -and $Command -eq 'review') {
                        $state = Read-StateReadOnly $stateFile
                        $revEntry = if (
                            $state.Contains('orca') -and $state.orca -is [System.Collections.IDictionary] -and
                            $state.orca.Contains('runs') -and $state.orca.runs -is [System.Collections.IDictionary] -and
                            $state.orca.runs.Contains($stepName) -and $state.orca.runs[$stepName] -is [System.Collections.IDictionary]
                        ) { $state.orca.runs[$stepName] } else { $null }
                        if ($null -eq $revEntry) {
                            Set-Stop '收集' "state.json 里没有 $stepName 的派发记录；核实后重跑本命令" 1
                            $proceed = $false
                        } elseif (Test-EntryCollected $revEntry) {
                            $collOk = $revEntry.Contains('collected_ok') -and $revEntry['collected_ok'] -eq $true
                            $chk = Get-DictField $revEntry 'check' ''
                            $out = Get-DictField $revEntry 'outcome' ''
                            if ($collOk -and $chk -ceq 'CHECK_OK' -and $out -ceq 'succeeded') {
                                $reviewOk = $true
                                $v = Get-DictField $revEntry 'verdict' '-'
                                $accAt = Get-DictField $revEntry 'accepted_at' ''
                                $reviewSummary = if ($accAt) { "$v(accepted)" } else { $v }
                                "SKIP_COLLECT $stepName（状态已有收集结果：$reviewSummary）"
                            } else {
                                $reviewOk = $false
                                $oShow = if ($out) { $out } else { '-' }
                                $cShow = if ($chk) { $chk } else { '-' }
                                $reviewSummary = Format-CollectFailedSummary $revEntry
                                "SKIP_COLLECT $stepName（状态已有未成功的收集结果：outcome=$oShow check=$cShow；恢复见 references/orca.md）"
                            }
                        } else {
                            $deadline = [datetime]::UtcNow.AddMinutes($WaitMinutes)
                            $pollMs = [int][Math]::Max(50, [Math]::Round($PollSeconds * 1000))
                            $inboxFailures = 0
                            while ($true) {
                                $cParams = @{ Command = 'collect'; Task = $Task; Name = $stepName; Root = $Root; Orca = $Orca }
                                if ($Repo) { $cParams.Repo = $Repo }
                                $cRes = Invoke-Task $cParams
                                $first = if ($cRes.Lines.Count) { $cRes.Lines[0] } else { '' }
                                if ($first -match '^COLLECT_OK\s') {
                                    Emit-Lines $cRes.Lines
                                    $reviewOk = $true
                                    $reviewSummary = if ($first -match '\breview=(\S+)') { $Matches[1] } else { '-' }
                                    break
                                }
                                if ($first -match '^COLLECT_FAILED\s') {
                                    Emit-Lines $cRes.Lines
                                    $reviewOk = $false
                                    $revAfter = $null
                                    try {
                                        $stAfterCol = Read-StateReadOnly $stateFile
                                        if ($stAfterCol.Contains('orca') -and $stAfterCol.orca -is [System.Collections.IDictionary] -and
                                            $stAfterCol.orca.Contains('runs') -and $stAfterCol.orca.runs -is [System.Collections.IDictionary] -and
                                            $stAfterCol.orca.runs.Contains($stepName) -and $stAfterCol.orca.runs[$stepName] -is [System.Collections.IDictionary]) {
                                            $revAfter = $stAfterCol.orca.runs[$stepName]
                                        }
                                    } catch { }
                                    $reviewSummary = Format-CollectFailedSummary $revAfter $first
                                    'NOTE 收集未成功：恢复见 references/orca.md'
                                    break
                                }
                                if ($first -match '^COLLECT_PENDING\s') {
                                    $inboxFailures = 0
                                    $hasEscalation = ($first -match '；收到 ([^（]+)') -and (($Matches[1] -split ',\s*') -contains 'escalation')
                                    if ($hasEscalation) {
                                        Emit-Lines $cRes.Lines
                                        Set-Stop '收集' '收到 escalation，不再等待；按 references/orca.md 处理后再重跑本命令' 1
                                        $proceed = $false
                                        break
                                    }
                                    $remainingMs = ($deadline - [datetime]::UtcNow).TotalMilliseconds
                                    if ($remainingMs -le 0) {
                                        Emit-Lines $cRes.Lines
                                        Set-Stop '收集' "等待 $stepName 超过上限（$WaitMinutes 分钟）；重跑本命令可继续等待" 1
                                        $proceed = $false
                                        break
                                    }
                                    [System.Threading.Thread]::Sleep([Math]::Min($pollMs, [int][Math]::Ceiling($remainingMs)))
                                    continue
                                }
                                if ($cRes.Lines | Where-Object { $_ -match '读不了 Orca 收件箱：' }) {
                                    $inboxFailures++
                                    if ($inboxFailures -ge 3) {
                                        Emit-Lines $cRes.Lines
                                        $errCode = if ($cRes.Code -ne 0) { $cRes.Code } else { 2 }
                                        Set-Stop '收集' '连续 3 次读不了 Orca 收件箱；排查 Orca 后重跑本命令' $errCode
                                        $proceed = $false
                                        break
                                    }
                                    $remainingMs = ($deadline - [datetime]::UtcNow).TotalMilliseconds
                                    if ($remainingMs -le 0) {
                                        Emit-Lines $cRes.Lines
                                        Set-Stop '收集' "等待 $stepName 超过上限（$WaitMinutes 分钟）；重跑本命令可继续等待" 1
                                        $proceed = $false
                                        break
                                    }
                                    [System.Threading.Thread]::Sleep([Math]::Min($pollMs, [int][Math]::Ceiling($remainingMs)))
                                    continue
                                }
                                Emit-Lines $cRes.Lines
                                $errCode = if ($cRes.Code -ne 0) { $cRes.Code } else { 1 }
                                Set-Stop '收集' "collect 失败（退出码 $($cRes.Code)）；处理后重跑本命令" $errCode
                                $proceed = $false
                                break
                            }
                        }
                    }

                    if ($proceed -and $Command -eq 'review') {
                        "ROUND_DONE $Task $roundTag test=$testSummary review=$reviewSummary"
                        $script:exitCode = if ($testOk -and $reviewOk) { 0 } else { 1 }
                    }
                }
            }
        }
    }
} catch {
    Set-Stop '异常' "$($_.Exception.Message)；处理后重跑本命令" 2
} finally {
    if ($null -ne $lockHandle) { $lockHandle.Dispose() }
}
exit $script:exitCode
