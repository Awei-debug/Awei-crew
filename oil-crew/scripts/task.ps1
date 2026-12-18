# 按项目配置（工具目录里的 crew.json）执行多 Agent 协作任务流程的通用脚本。
# 用法：pwsh -NoProfile -File <oil-crew>\scripts\task.ps1 <命令> -Task <任务号> [-Root <工具目录>] [参数]
#   start     从主分支建分支 agent/<任务号> 和工作树 wt\<任务号>，记下基线，把任务卡模板复制成 tasks\<任务号>\card.md
#   prompt    -Template <模板名> -Name <名> [-Round <轮次>] [-Ids <问题编号>] [-Extra <补充说明>] [-Items <问题清单文件>]
#             用技能里 templates\<模板名>.md 生成 tasks\<任务号>\prompts\<名>.md；RULES TASK WT BRANCH BASE HEAD PREV CARD 自动填；
#             STANDARD_REVIEW、STANDARD_REREVIEW 把兄弟技能 oil-code-review 的 references\standard.md 的「首审」「复审」一节原文内联进来
#   run       -Runner agy|codex [-Role dev|review] -Name <名> [-PromptFile <文件>] [-Resume] [-GuardMinutes <分钟>]
#             经 run-delegate.ps1 调用（dev 写，review 只读；不给 -Role 时 agy=dev、codex=review），提示词默认是 prompts\<名>.md；
#             -Resume 续接 state.json 里记下的同一 Runner 的会话；跑完自动做 check
#   dispatch  -Runner agy|codex [-Role dev|review] -Name <名> [-PromptFile <文件>] [-Resume] [-ResumeFrom <任务号>]
#             [-Model <id>] [-Effort <low|medium|high|xhigh|max>] [-Orca <命令>]
#             用 Orca 派发（代替 run）：首次 worker-start 用按次参数或配置固定值（固定强度转小写），最终模型为空时拒绝；
#             续接核对角色、模型和强度后用 send。跨卡开发续接自动加工作树说明。派发记录写进 state.json，回执存 logs\<名>.dispatch.json
#   collect   -Name <名> [-Orca <命令>]
#             收到 worker_done 后运行：报告原文存进 logs\<名>.md（agy 取 worker_done 正文；codex 的 dev 角色取 transcript 最后一段和 worker_done 正文里较长的，
#             review 角色会防截断、判双边结论冲突并遇到 source_changed 时自动重读，细节见 references/orca.md），
#             review 角色读审查结论并用 -ReadOnly 自动 check，dev 角色核对工作树并按任务卡范围 check；结果写回 state.json 的 orca.runs
#   check     -Name <名> [-ReadOnly]
#             主分支没动；HEAD 在最近的快照上；改动都在任务卡 allow 代码块列的文件里；没删文件；
#             按 crew.json 的 test_rules 查删测试（旧断言多重集全在时只提示 TEST_RENAMED，少断言或未配 assert_pattern 判 TEST_REMOVED；
#             测试名都在但少旧断言只提示；新增跳过行判 TEST_SKIPPED；未配置 test_rules 时跳过并在结论注明）；改过的文本文件无 BOM（CRLF 只提示）。-ReadOnly：什么都不许改
#   accept    -Name <审查名> -Items <分诊文件>
#             对最晚派发的 review（当前 HEAD 树、已收集成功、NEEDS_CHANGES）记录主控接受时间与相对任务目录的分诊文件
#   test      -Name <名>    在工作树里跑 crew.json 配置的 test_command，输出进 logs\<名>.log，按退出码或 SUITE 行汇总打印一行结论，结果写回 state.json 的 tests
#   snapshot  -Name <名> [-Force]    check 通过后提交 wip(<任务号>): <名>；-Force 门禁只查主分支、HEAD 和分支（主控自己的改动），测试改名照常记下
#   squash    -MessageFile <文件> [-Onto <提交>]
#             校验提交说明格式（多行时第二行须为空行），留备份分支 agent/<任务号>-wip，把 -Onto（默认基线）之后的提交压成一个，并核对树不变
#   status    只读打印单卡或多卡（-Task 'T01,T02'）摘要、门禁、未收集派发（多卡）与合在一起的 6 列各轮记录表；不调 Orca、不写文件
# 每个命令只打印结论（status 打印多行），细节在 tasks\<任务号>\logs\ 和 checks\。退出码：0 通过；1 检查、运行或测试没过；2 用法或环境错误。
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('start', 'prompt', 'run', 'dispatch', 'collect', 'check', 'accept', 'test', 'snapshot', 'squash', 'status')][string]$Command,
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]*(?:\s*,\s*[A-Za-z0-9][A-Za-z0-9._-]*)*$')][string]$Task,
    [ValidatePattern('^$|^[A-Za-z0-9][A-Za-z0-9._-]*$')][string]$Name = '',
    [ValidateSet('agy', 'codex')][string]$Runner = 'agy',
    [ValidateSet('', 'dev', 'review')][string]$Role = '',
    [string]$PromptFile = '',
    [switch]$Resume,
    [ValidatePattern('^$|^[A-Za-z0-9][A-Za-z0-9._-]*$')][string]$ResumeFrom = '',
    [int]$GuardMinutes = 60,
    [switch]$ReadOnly,
    [string]$Template = '',
    [string]$Round = '',
    [string]$Ids = '',
    [string]$Extra = '',
    [string]$Items = '',
    [switch]$Force,
    [string]$MessageFile = '',
    [string]$Onto = '',
    [string]$Repo = '',
    [string]$Root = (Get-Location).Path,
    [string]$Delegate = (Join-Path $PSScriptRoot 'run-delegate.ps1'),
    [string]$Orca = $(if ($env:ORCA_CLI_COMMAND) { $env:ORCA_CLI_COMMAND } else { 'orca' }),
    [ValidateNotNullOrEmpty()][string]$Model,
    [ValidateSet('low', 'medium', 'high', 'xhigh', 'max')][string]$Effort
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false   # git 等外部命令的退出码由下面自己判断

$origCwd = (Get-Location).Path
function Resolve-Abs([string]$PathValue, [string]$BaseDir) {
    if ([IO.Path]::IsPathRooted($PathValue)) { return [IO.Path]::GetFullPath($PathValue) }
    [IO.Path]::GetFullPath((Join-Path $BaseDir $PathValue))
}

function Quote-PsSingle([string]$Value) {
    "'" + ($Value -replace "['‘’‚‛]", '$0$0') + "'"   # PowerShell 也把这几个弯单引号当单引号
}

$Root       = Resolve-Abs $Root $origCwd
$crewFile   = Join-Path $Root 'crew.json'
$skillRoot  = Split-Path -Parent $PSScriptRoot
$templates  = Join-Path $skillRoot 'templates'
$standardFile = Join-Path (Split-Path -Parent $skillRoot) 'oil-code-review\references\standard.md'
$standardSections = [ordered]@{ STANDARD_REVIEW = '首审'; STANDARD_REREVIEW = '复审' }
$wt         = Join-Path $Root "wt\$Task"
$dir        = Join-Path $Root "tasks\$Task"
$branch     = "agent/$Task"
$stateFile     = Join-Path $dir 'state.json'
$stateLockFile = Join-Path $dir 'state.json.lock'
$card       = Join-Path $dir 'card.md'
$textFile   = '\.(py|md|json|jsonl|ps1|txt|toml|ya?ml|svg|sh|cfg|ini)$'

function Invoke-Git([string[]]$GitArgs) {
    # 返回 stdout 的非空行；失败时连同 stderr 一起抛出
    $ErrorActionPreference = 'Continue'
    $out = & git -c core.quotepath=false --no-optional-locks @GitArgs 2>&1
    $code = $LASTEXITCODE
    if ($code -ne 0) { throw "git $($GitArgs -join ' ') 失败（退出码 $code）：$((@($out) | ForEach-Object { "$_" }) -join ' / ')" }
    @($out | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] } | ForEach-Object { "$_" } | Where-Object { $_ -ne '' })
}

function Need([string]$Value, [string]$What) { if (-not $Value) { throw "$Command 需要 $What" } }

# 角色决定读写：dev 写、按任务卡范围检查；review 只读、读审查结论。没给 -Role 时沿用旧约定 agy=dev、codex=review。
function Get-Role([string]$RunnerName, [string]$Explicit) {
    if ($Explicit) { return $Explicit }
    if ($RunnerName -eq 'codex') { 'review' } else { 'dev' }
}

# 审查标准按二级标题取一节原文，去掉首尾空行；文件或这一节不在就报错，不生成残缺的提示词。
function Get-StandardSection([string]$Heading) {
    if (-not (Test-Path -LiteralPath $standardFile -PathType Leaf)) { throw "找不到审查标准 $standardFile（模板要内联它的「$Heading」一节）" }
    $std = Get-Content -LiteralPath $standardFile -Raw -Encoding utf8
    $m = [regex]::Match($std, '(?ms)^## ' + [regex]::Escape($Heading) + '[ \t]*\r?\n(.*?)(?=^## |\z)')
    $body = if ($m.Success) { $m.Groups[1].Value.Trim([char[]]"`r`n") } else { '' }
    if (-not $body) { throw "审查标准 $standardFile 里没有「$Heading」一节，或这一节是空的" }
    $body
}

function Get-PromptPath {
    $p = if ($PromptFile) { Resolve-Abs $PromptFile $origCwd } else { Join-Path $dir "prompts\$Name.md" }
    if (-not (Test-Path -LiteralPath $p)) {
        $hint = if ($PromptFile) {
            "处理：确认 -PromptFile 路径存在，或先用 task.ps1 prompt -Task $Task -Template <模板> -Name $Name 生成"
        } else {
            "处理：先用 task.ps1 prompt -Task $Task -Template <模板> -Name $Name 生成"
        }
        throw "没有提示词文件 $p`n$hint"
    }
    $p
}

function Get-ReportGitRoot([string]$Report) {
    # 报告的 Git 根只从首个非空行取，正文里的文件路径和命令不参与。
    $line = $Report -split '\r?\n' | Where-Object { $_.Trim() } | Select-Object -First 1
    if (-not $line) { return }
    $label = '^(?:(?:[-+*]|\d+[.)])\s+)?(?:\*\*)?(?:当前(?:的)?\s*(?:\*\*\s*)?)?Git\s*(?:根(?:目录)?|root)(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*'
    $path = $line.Trim() -replace $label
    $executable = '\.(?:exe|com|cmd|bat|ps1)'
    if ($path -match '^(?:(?<quote>[`"''])(?<path>.+?)\k<quote>|\u201c(?<path>[^\u201d]+)\u201d|\u2018(?<path>[^\u2019]+)\u2019)(?<tail>.*)$') {
        $tail = $Matches.tail
        $path = $Matches.path
        if ($tail -match '^\s*[-/][-\w]' -and $path -match ($executable + '$')) { return }
    } else {
        $path = $path -replace '(?:\s*(?:[。！？；，、,.!?]|（[^（）]*）|\([^()]*\)))+\s*$', ''
        if ($path -match '[：`]' -or $path -match ($executable + '\s+[-/][-\w]')) { return }
    }
    if ($path -match '^(?:[a-z]:[\\/]|[\\/]{2}[^\\/\s]+[\\/][^\\/\s]+)[^<>:"|?*\x00-\x1f]*$') { return $path }
}

function Test-SameGitRoot([string]$Left, [string]$Right) {
    $Left.Replace('\', '/').TrimEnd('/') -ieq $Right.Replace('\', '/').TrimEnd('/')
}

function Assert-ReadyToRun($State) {
    # 派活或跑测试前：HEAD 在最近的快照上，工作树没有未提交的改动
    $head = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD'))[0]
    if ($head -ne $State.head) { throw "HEAD 是 $head，不在最近的快照 $($State.head) 上" }
    if (@(Invoke-Git @('-C', $wt, 'status', '--porcelain', '--untracked-files=all')).Count) { throw '工作树有没提交的改动：先 snapshot' }
}

function Get-CommitTree([string]$RepoPath, [string]$Rev) {
    if (-not $RepoPath -or -not $Rev) { return '' }
    try {
        $t = @(Invoke-Git @('-C', $RepoPath, 'rev-parse', "$Rev^{tree}"))
        if ($t.Count -and $t[0]) { return ([string]$t[0]).Trim() }
    } catch { }
    ''
}

function Get-DirtyWorktreeFiles([string]$WtPath) {
    $files = [System.Collections.Generic.List[string]]::new()
    foreach ($ln in @(Invoke-Git @('-C', $WtPath, 'status', '--porcelain', '--untracked-files=all'))) {
        if ($ln.Length -ge 4) { $files.Add($ln.Substring(3)) }
        elseif ($ln) { $files.Add($ln) }
    }
    [string[]]@($files)
}

function Get-TestCommandHash([object]$RawCommand, [string]$PyPath) {
    $cmd = if ($null -eq $RawCommand) { '' } else { [string]$RawCommand }
    if (-not $cmd.Trim()) { return '' }
    $pyVal = if ($null -eq $PyPath) { '' } else { $PyPath }
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes("$cmd`0$pyVal")
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '').ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
}

function Test-IsQualifyingTest([object]$Entry, [string]$TargetTree, [string]$TargetHash) {
    if ($Entry -isnot [System.Collections.IDictionary]) { return $false }
    if (-not $TargetTree -or -not $TargetHash) { return $false }
    $res = Get-DictField $Entry 'result' ''
    if ($res -ne 'passed') { return $false }
    if (-not ($Entry.Contains('passed') -and $Entry['passed'] -eq $true)) { return $false }
    if (-not ($Entry.Contains('clean') -and $Entry['clean'] -eq $true)) { return $false }
    if ($Entry.Contains('clean_before') -and $Entry['clean_before'] -ne $true) { return $false }
    $tTree = Get-DictField $Entry 'tree' ''
    $tHash = Get-DictField $Entry 'command_hash' ''
    ($tTree -ceq $TargetTree) -and ($tHash -ceq $TargetHash)
}

function Test-ProcessAlive([int]$ProcId, [object]$ExpectedStarted) {
    if ($ProcId -le 0) { return $false }
    try {
        $p = [System.Diagnostics.Process]::GetProcessById($ProcId)
        try {
            if ($p.HasExited) { return $false }
            if ($null -eq $ExpectedStarted) { return $true }
            $rawStart = ([string]$ExpectedStarted).Trim()
            if (-not $rawStart) { return $true }
            $expUtc = if ($ExpectedStarted -is [datetime]) { $ExpectedStarted.ToUniversalTime() } else { ([datetime]$rawStart).ToUniversalTime() }
            $actUtc = $p.StartTime.ToUniversalTime()
            return ([Math]::Abs(($actUtc - $expUtc).TotalMilliseconds) -le 100)
        } finally {
            $p.Dispose()
        }
    } catch {
        return $false
    }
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

function Get-ReviewEntryInfo($State) {
    $best = $null
    $bestTicks = [long]-1
    $bestSeq = -1
    $invalidNames = [System.Collections.Generic.List[string]]::new()
    foreach ($item in (Get-AllRunEntries $State)) {
        $r = $item.Run
        $rnr = Get-DictField $r 'runner' ''
        $explicitRole = (Get-DictField $r 'role' '').ToLowerInvariant()
        $isRev = if ($explicitRole) { $explicitRole -eq 'review' } else { $rnr -eq 'codex' }
        if (-not $isRev) { continue }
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

function Get-TestEntryStatus([object]$Entry, [string]$HeadTree, [string]$CmdHash) {
    if ($Entry -isnot [System.Collections.IDictionary]) {
        return [pscustomobject]@{ State = '旧格式'; Clean = $false; Legacy = $true }
    }
    $res = Get-DictField $Entry 'result' ''
    if ($res -eq 'running') {
        $pidVal = 0
        if ($Entry.Contains('pid') -and $null -ne $Entry['pid']) {
            try { $pidVal = [int]$Entry['pid'] } catch { $pidVal = 0 }
        }
        $pidStart = if ($Entry.Contains('pid_started')) { $Entry['pid_started'] } else { $null }
        $alive = Test-ProcessAlive $pidVal $pidStart
        return [pscustomobject]@{ State = $(if ($alive) { '运行中' } else { '未完成' }); Clean = $false; Legacy = $false }
    }
    $tTree = Get-DictField $Entry 'tree' ''
    $tHash = Get-DictField $Entry 'command_hash' ''
    if (-not $tTree -or -not $tHash) {
        return [pscustomobject]@{ State = '旧格式'; Clean = $false; Legacy = $true }
    }
    if (($HeadTree -and $tTree -cne $HeadTree) -or ($CmdHash -and $tHash -cne $CmdHash)) {
        return [pscustomobject]@{ State = '已过期'; Clean = ($Entry['clean'] -eq $true); Legacy = $false }
    }
    $cleanOk = $Entry.Contains('clean') -and $Entry['clean'] -eq $true
    if ($res -eq 'passed') {
        return [pscustomobject]@{ State = '通过'; Clean = $cleanOk; Legacy = $false }
    }
    if ($res -eq 'timeout') {
        return [pscustomobject]@{ State = '超时'; Clean = $cleanOk; Legacy = $false }
    }
    [pscustomobject]@{ State = '失败'; Clean = $cleanOk; Legacy = $false }
}

function Resolve-TaskTriageFile([string]$PathValue, [string]$BaseDir, [string]$TaskDir) {
    $abs = Resolve-Abs $PathValue $BaseDir
    $full = [IO.Path]::GetFullPath($abs)
    $taskFull = [IO.Path]::GetFullPath($TaskDir)
    $taskDirPrefix = $taskFull.TrimEnd('\', '/') + '\'
    if (-not $full.StartsWith($taskDirPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        return [pscustomobject]@{ Ok = $false; FullPath = $full; RelPath = ''; Reason = "分诊文件必须在本任务目录 $TaskDir 内：$full" }
    }
    $rel = ([IO.Path]::GetRelativePath($taskFull, $full)).Replace('\', '/')
    if (-not $rel -or $rel -eq '.' -or $rel.StartsWith('../') -or $rel -eq '..' -or [IO.Path]::IsPathRooted($rel)) {
        return [pscustomobject]@{ Ok = $false; FullPath = $full; RelPath = ''; Reason = "分诊文件必须在本任务目录 $TaskDir 内：$full" }
    }
    if (-not (Test-Path -LiteralPath $full -PathType Leaf)) {
        return [pscustomobject]@{ Ok = $false; FullPath = $full; RelPath = $rel; Reason = "分诊文件不存在：$full" }
    }
    [pscustomobject]@{ Ok = $true; FullPath = $full; RelPath = $rel; Reason = '' }
}

function Test-LatestReviewEligible($State, [string]$TreeRepo, [string]$HeadTree, [string]$ExpectedName = '') {
    $revInfo = Get-ReviewEntryInfo $State
    if ($revInfo.InvalidNames.Count -gt 0) {
        return [pscustomobject]@{
            Ok      = $false
            Reason  = "审查 $($revInfo.InvalidNames -join ', ') 缺少或无法解析 started 时间戳，请补上 started 后再重跑"
            Review  = $null
            Verdict = ''
        }
    }
    $rev = $revInfo.Latest
    if ($null -eq $rev) {
        return [pscustomobject]@{ Ok = $false; Reason = '缺少 review 审查记录'; Review = $null; Verdict = '' }
    }
    if ($ExpectedName -and ($ExpectedName -cne $rev.Name)) {
        return [pscustomobject]@{ Ok = $false; Reason = "$ExpectedName 不是派发时间最晚的那次审查（最晚是 $($rev.Name)）"; Review = $rev; Verdict = '' }
    }
    $rObj = $rev.Run
    $rName = $rev.Name
    $revTree = Get-DictField $rObj 'tree' ''
    if (-not $revTree) {
        $revHead = Get-DictField $rObj 'head' ''
        if ($revHead) { $revTree = Get-CommitTree $TreeRepo $revHead }
    }
    if (-not $revTree) {
        return [pscustomobject]@{ Ok = $false; Reason = "审查 $rName 缺少派发时的代码树记录，请重跑审查"; Review = $rev; Verdict = '' }
    }
    if (-not $HeadTree -or $revTree -cne $HeadTree) {
        return [pscustomobject]@{ Ok = $false; Reason = "最后一次审查 $rName 看的是旧代码树，请对当前 HEAD 重跑审查"; Review = $rev; Verdict = '' }
    }
    $revCollected = ((Get-DictField $rObj 'outcome' '') -ne '') -or
                    ((Get-DictField $rObj 'ended' '') -ne '') -or
                    ((Get-DictField $rObj 'check' '') -ne '')
    if (-not $revCollected) {
        return [pscustomobject]@{ Ok = $false; Reason = "最后一次审查 $rName 尚未 collect"; Review = $rev; Verdict = '' }
    }
    $collOk = $rObj.Contains('collected_ok') -and $rObj['collected_ok'] -eq $true
    $chkTag = Get-DictField $rObj 'check' ''
    $outTag = Get-DictField $rObj 'outcome' ''
    $outcomeOk = ($rev.Source -ne 'orca') -or ($outTag -ceq 'succeeded')
    if (-not $collOk -or ($chkTag -cne 'CHECK_OK') -or -not $outcomeOk) {
        $outShow = if ($outTag) { $outTag } else { '-' }
        $chkShow = if ($chkTag) { $chkTag } else { '-' }
        return [pscustomobject]@{ Ok = $false; Reason = "最后一次审查 $rName 收集未成功（outcome=$outShow check=$chkShow）"; Review = $rev; Verdict = '' }
    }
    [pscustomobject]@{ Ok = $true; Reason = ''; Review = $rev; Verdict = (Get-DictField $rObj 'verdict' '-') }
}

function Get-MergeGateStatus($State, [string]$TreeRepo, [string]$HeadTree, [string]$CmdHash, [string]$TaskDir = $dir) {
    $reasons = [System.Collections.Generic.List[string]]::new()
    $testsObj = if ($State -is [System.Collections.IDictionary] -and $State.Contains('tests') -and $State.tests -is [System.Collections.IDictionary]) {
        $State.tests
    } else {
        $null
    }
    $hasQualifyingTest = $false
    $hasLegacyTest = $false
    $hasDirtyCurrentPass = $false
    $dirtySample = ''
    $hasFailedCurrent = $false
    $hasExpiredTest = $false
    if ($null -ne $testsObj -and $testsObj.Count -gt 0) {
        foreach ($tk in $testsObj.Keys) {
            $te = $testsObj[$tk]
            if (Test-IsQualifyingTest $te $HeadTree $CmdHash) {
                $hasQualifyingTest = $true
                break
            }
            if ($te -isnot [System.Collections.IDictionary]) { $hasLegacyTest = $true; continue }
            $tTree = Get-DictField $te 'tree' ''
            $tHash = Get-DictField $te 'command_hash' ''
            if (-not $tTree -or -not $tHash) {
                $hasLegacyTest = $true
                continue
            }
            if (($HeadTree -and $tTree -ceq $HeadTree) -and ($CmdHash -and $tHash -ceq $CmdHash)) {
                $res = Get-DictField $te 'result' ''
                if ($res -eq 'passed' -and -not ($te.Contains('clean') -and $te['clean'] -eq $true)) {
                    $hasDirtyCurrentPass = $true
                    $df = if ($te.Contains('dirty_files') -and $null -ne $te['dirty_files']) { @($te['dirty_files']) -join ', ' } else { '' }
                    if ($df) { $dirtySample = $df }
                } else {
                    $hasFailedCurrent = $true
                }
            } else {
                $hasExpiredTest = $true
            }
        }
    }
    if (-not $hasQualifyingTest) {
        if ($null -eq $testsObj -or $testsObj.Count -eq 0) {
            $reasons.Add('缺少测试记录：请先运行 task.ps1 test')
        } elseif ($hasDirtyCurrentPass) {
            $detail = if ($dirtySample) { "（变化文件：$dirtySample）" } else { '' }
            $reasons.Add("测试前后工作树不干净${detail}：请保持工作树干净后重跑 test")
        } elseif ($hasFailedCurrent) {
            $reasons.Add('当前代码树和命令上没有通过的干净测试记录：请重跑 test')
        } elseif ($hasExpiredTest) {
            $reasons.Add('测试记录已过期（代码树或 test_command/python 已变化）：请重跑 test')
        } elseif ($hasLegacyTest) {
            $reasons.Add('测试记录为旧格式（缺少代码树或命令哈希）：请重跑 test')
        } else {
            $reasons.Add('缺少合格测试记录：请重跑 test')
        }
    }

    $gateOkLine = ''
    $statusBasis = ''
    $revCheck = Test-LatestReviewEligible $State $TreeRepo $HeadTree
    if (-not $revCheck.Ok) {
        $reasons.Add($revCheck.Reason)
    } else {
        $rev = $revCheck.Review
        $rObj = $rev.Run
        $rName = $rev.Name
        $vTag = $revCheck.Verdict
        $accAt = Get-DictField $rObj 'accepted_at' ''
        $accItems = Get-DictField $rObj 'accepted_items' ''
        if ($vTag -ceq 'PASS') {
            $gateOkLine = "GATE_OK $rName PASS"
            $statusBasis = "审查通过 $rName"
        } elseif ($vTag -ceq 'NEEDS_CHANGES' -and $accAt -and $accItems) {
            $triage = Resolve-TaskTriageFile $accItems $TaskDir $TaskDir
            if (-not $triage.Ok) {
                $reasons.Add("最后一次审查 $rName 的接受分诊文件缺失或越界：$accItems")
            } else {
                $gateOkLine = "GATE_OK $rName ACCEPTED $($triage.RelPath)"
                $statusBasis = "主控接受 $rName"
            }
        } else {
            $reasons.Add("最后一次审查 $rName 结论为 $vTag（需要 PASS 或主控 accept）")
        }
    }

    [pscustomobject]@{
        Allowed     = ($reasons.Count -eq 0)
        Reason      = ($reasons -join '；')
        GateOkLine  = $gateOkLine
        StatusBasis = $statusBasis
    }
}

function Assert-ReviewPromptFresh([string]$PromptPath, [string]$HeadSha, [string]$EntryName) {
    $body = Get-Content -LiteralPath $PromptPath -Raw -Encoding utf8
    if ($body.IndexOf($HeadSha, [StringComparison]::OrdinalIgnoreCase) -lt 0) {
        "PROMPT_STALE $EntryName 提示词 $PromptPath 未包含当前 HEAD $HeadSha"
        exit 1
    }
}

function Invoke-Orca([string[]]$OrcaArgs) {
    # 返回退出码、原文和解析后的 JSON（解析不了时 Json 为 $null）
    $ErrorActionPreference = 'Continue'
    $global:LASTEXITCODE = 0
    $out = & $Orca @OrcaArgs 2>$null
    $code = $LASTEXITCODE
    $text = (@($out) | ForEach-Object { "$_" }) -join "`n"
    $obj = $null
    try { $obj = $text | ConvertFrom-Json -AsHashtable } catch { }
    [pscustomobject]@{ Code = $code; Text = $text; Json = $obj }
}

function Get-OrcaError($Reply) {
    if ($Reply.Json -is [hashtable] -and $Reply.Json.error) { "$($Reply.Json.error.code): $($Reply.Json.error.message)" }
    else { "退出码 $($Reply.Code)：$($Reply.Text)" }
}

function Test-OrcaSourceChanged($Reply) {
    $Reply.Json -is [System.Collections.IDictionary] -and
        $Reply.Json.Contains('error') -and
        $Reply.Json['error'] -is [System.Collections.IDictionary] -and
        ([string]$Reply.Json['error']['code']) -eq 'source_changed'
}

function Read-OrcaTranscriptMessages([string]$DispatchId) {
    for ($attempt = 0; $attempt -lt 2; $attempt++) {
        $msgs = [System.Collections.Generic.List[object]]::new()
        $cursor = ''
        $retry = $false
        for ($i = 0; $i -lt 50; $i++) {
            $rArgs = @('orchestration', 'worker-read', '--dispatch', $DispatchId, '--source', 'transcript', '--limit', '200', '--json')
            if ($cursor) { $rArgs += @('--cursor', $cursor) }
            $wr = Invoke-Orca $rArgs
            if ($wr.Code -ne 0 -or -not ($wr.Json -is [hashtable] -and $wr.Json.ok)) {
                if ($attempt -eq 0 -and (Test-OrcaSourceChanged $wr)) {
                    $retry = $true
                    break
                }
                throw "读不了 transcript：$(Get-OrcaError $wr)"
            }
            $tr = $wr.Json.result.transcript
            $page = @($tr.messages | Where-Object { $_ })
            foreach ($m in $page) { $msgs.Add($m) }
            $cursor = [string]$tr.nextCursor
            if (-not $cursor -or $page.Count -eq 0) { break }
        }
        if (-not $retry) { return @($msgs) }
    }
}

function Get-ReviewVerdict([string]$Text) {
    if (-not $Text) { return '' }
    $lastLine = @($Text -split "`r?`n" | Where-Object { $_.Trim() }) | Select-Object -Last 1
    if ($lastLine -match '^\W*(PASS|NEEDS_CHANGES)\W*$') { return $Matches[1] }
    ''
}

function Test-TranscriptTextTruncated([string]$Text) {
    if (-not $Text) { return $false }
    $Text.TrimEnd().EndsWith("$([char]0x2026) (truncated)", [StringComparison]::Ordinal)
}

function Select-LongerCodexReport(
    [string]$TranscriptText,
    [string]$Body,
    [System.Collections.Generic.List[string]]$Notes
) {
    if (-not $TranscriptText) {
        $Notes.Add('NOTE transcript 里没有正文，存的是 worker_done 的正文')
        return $Body
    }
    if ($Body.Length -gt $TranscriptText.Length) {
        $Notes.Add('NOTE worker_done 正文比 transcript 最后一段长，存的是 worker_done 的正文')
        return $Body
    }
    $TranscriptText
}

function Get-MessagePayload($Message) {
    # inbox --full 里 payload 是 JSON 字符串，简略视图里是对象
    $p = $Message.payload
    if ($p -is [string]) { try { $p = $p | ConvertFrom-Json -AsHashtable } catch { $p = $null } }
    if ($p -is [hashtable]) { $p } else { @{} }
}

function Get-RootException([System.Exception]$Ex) {
    if ($Ex -is [System.Management.Automation.MethodInvocationException] -and $null -ne $Ex.InnerException) {
        return $Ex.InnerException
    }
    $Ex
}

function Get-LockWaitMs {
    $raw = $env:OIL_CREW_LOCK_WAIT_MS
    if ([string]::IsNullOrWhiteSpace($raw)) { return 10000 }
    $val = 0
    if ([int]::TryParse($raw.Trim(), [ref]$val) -and $val -ge 0) { return $val }
    throw "OIL_CREW_LOCK_WAIT_MS 必须是非负整数：$raw"
}

function Read-StateFrom([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { throw "没有 ${Path}：先运行 start" }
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

function Read-State {
    Read-StateFrom $stateFile
}

function Acquire-StateLock([int]$WaitMs) {
    $lockDir = Split-Path -Parent $stateLockFile
    if (-not (Test-Path -LiteralPath $lockDir)) {
        New-Item -ItemType Directory -Force -Path $lockDir | Out-Null
    }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $sleepMs = 20
    while ($true) {
        try {
            return [System.IO.File]::Open(
                $stateLockFile,
                [System.IO.FileMode]::OpenOrCreate,
                [System.IO.FileAccess]::ReadWrite,
                [System.IO.FileShare]::None
            )
        } catch {
            $ex = Get-RootException $_.Exception
            $isContention = ($ex -is [System.IO.IOException]) -and ($ex.HResult -eq -2147024864 -or $ex.HResult -eq -2147024863)
            if (-not $isContention) { throw }
            $remaining = $WaitMs - $sw.ElapsedMilliseconds
            if ($remaining -le 0) { return $null }
            [System.Threading.Thread]::Sleep([Math]::Min($sleepMs, [int]$remaining))
        }
    }
}

function Write-StateAtomic($State) {
    $json = ($State | ConvertTo-Json -Depth 5) + [Environment]::NewLine
    $tmpFile = Join-Path $dir ('state.json.tmp.' + [guid]::NewGuid().ToString('N'))
    try {
        [System.IO.File]::WriteAllText($tmpFile, $json, [System.Text.UTF8Encoding]::new($false))
        $maxRetries = 15
        for ($attempt = 0; $attempt -le $maxRetries; $attempt++) {
            try {
                [System.IO.File]::Move($tmpFile, $stateFile, $true)
                return
            } catch {
                $ex = Get-RootException $_.Exception
                $retryable = ($ex -is [System.IO.IOException] -and $ex -isnot [System.IO.DirectoryNotFoundException] -and $ex -isnot [System.IO.PathTooLongException]) -or ($ex -is [System.UnauthorizedAccessException])
                if (-not $retryable -or $attempt -eq $maxRetries) { throw }
                [System.Threading.Thread]::Sleep(20)
            }
        }
    } finally {
        if (Test-Path -LiteralPath $tmpFile) {
            Remove-Item -LiteralPath $tmpFile -Force -ErrorAction SilentlyContinue
        }
    }
}

function Update-State {
    param(
        [Parameter(Mandatory)][scriptblock]$Mutate,
        [switch]$CreateNew,
        [string]$WriteFailedContext = ''
    )
    $lockWait = Get-LockWaitMs
    $lockStream = $null
    $lockTimedOut = $false
    $lockWriteErr = $null
    try {
        $lockStream = Acquire-StateLock $lockWait
        if ($null -eq $lockStream) {
            $lockTimedOut = $true
        } else {
            if ($CreateNew) {
                if (Test-Path -LiteralPath $stateFile) { throw "$stateFile 已经存在" }
                $latestState = [ordered]@{}
            } else {
                $latestState = Read-State
            }
            $null = & $Mutate $latestState
            Write-StateAtomic $latestState
        }
    } catch {
        $lockWriteErr = $_.Exception.Message
    } finally {
        if ($null -ne $lockStream) { $lockStream.Dispose() }
    }
    if ($lockTimedOut) {
        "STATE_LOCK_TIMEOUT $stateLockFile"
        if ($WriteFailedContext) { "STATE_WRITE_FAILED $WriteFailedContext" }
        exit 2
    }
    if ($null -ne $lockWriteErr) {
        "ERROR $lockWriteErr"
        if ($WriteFailedContext) { "STATE_WRITE_FAILED $WriteFailedContext" }
        exit 2
    }
}

function Format-ShortSha([object]$Sha) {
    if ($null -eq $Sha) { return '-' }
    $text = ([string]$Sha).Trim()
    if (-not $text) { return '-' }
    if ($text.Length -gt 7) { return $text.Substring(0, 7) }
    $text
}

function Format-Timestamp([object]$Value) {
    if ($null -eq $Value) { return '-' }
    if ($Value -is [datetime]) {
        $u = $Value.ToUniversalTime()
        if ($u.Ticks % 10000000 -eq 0) { return $u.ToString('yyyy-MM-ddTHH:mm:ssZ') }
        return $u.ToString('o')
    }
    $text = ([string]$Value).Trim()
    if ($text) { $text } else { '-' }
}

function Get-RoundPrefix([string]$EntryName) {
    if ($EntryName -cmatch '^(r([0-9]+))(?:$|[^0-9])') {
        return [pscustomobject]@{ Key = $Matches[1]; Num = [int]$Matches[2] }
    }
}

function Get-DictField([object]$Dict, [string]$Key, [string]$Default = '-') {
    if ($Dict -isnot [System.Collections.IDictionary] -or -not $Dict.Contains($Key)) { return $Default }
    $val = $Dict[$Key]
    if ($null -eq $val) { return $Default }
    $text = ([string]$val).Trim()
    if ($text -eq '') { $Default } else { $text }
}

function Format-DraftRunCell([object]$Run, [bool]$IsReview, [bool]$Collected) {
    $modelVal = Get-DictField $Run 'model' ''
    $effortVal = Get-DictField $Run 'effort' ''
    $modelPart = if ($modelVal -and $effortVal) { "$modelVal $effortVal" }
                 elseif ($modelVal) { $modelVal }
                 elseif ($effortVal) { "- $effortVal" }
                 else { '-' }
    $dispRaw = Get-DictField $Run 'dispatch' ''
    $dispPart = if ($dispRaw) { "``$dispRaw``" } else { '-' }
    $secRaw = Get-DictField $Run 'seconds' ''
    $secPart = if ($secRaw -ne '') { $secRaw } elseif (-not $Collected) { '未 collect' } else { '-' }
    $base = "$modelPart，$dispPart，$secPart"
    $outcomeVal = Get-DictField $Run 'outcome' ''
    $outcomeNote = if ($outcomeVal -and $outcomeVal -ne 'succeeded') { "outcome=$outcomeVal" } else { '' }
    if ($IsReview) {
        $verdict = Get-DictField $Run 'verdict' '-'
        $chk = Get-DictField $Run 'check' ''
        $accAt = Get-DictField $Run 'accepted_at' ''
        $accItems = Get-DictField $Run 'accepted_items' ''
        $revParts = [System.Collections.Generic.List[string]]::new()
        $revParts.Add($verdict)
        if ($accAt -and $accItems) { $revParts.Add("已接受（$accItems）") }
        elseif ($accAt) { $revParts.Add('已接受') }
        if ($chk -and $chk -ne '-' -and $chk -ne 'CHECK_OK') { $revParts.Add("只读检查 $chk") }
        if ($outcomeNote) { $revParts.Add($outcomeNote) }
        "$base：$($revParts -join '，')"
    } else {
        if ($outcomeNote) { "$base，$outcomeNote" } else { $base }
    }
}

function Format-DraftTestCell([object]$TestEntry, [string]$RunningLabel = '') {
    $raw = Get-DictField $TestEntry 'summary' '-'
    if ($raw -eq '-') {
        $secRaw = Get-DictField $TestEntry 'seconds' ''
        $secPart = if ($secRaw -ne '') { "${secRaw}s" } else { '-' }
        $resVal = Get-DictField $TestEntry 'result' ''
        if ($resVal -eq 'running') { return $(if ($RunningLabel) { $RunningLabel } else { '运行中' }) }
        if ($resVal -eq 'timeout') { return "TEST_TIMEOUT，$secPart" }
        if ($TestEntry -is [System.Collections.IDictionary] -and $TestEntry.Contains('passed') -and $null -ne $TestEntry['passed']) {
            $tag = if ([bool]$TestEntry['passed']) { 'TEST_OK' } else { 'TEST_FAILED' }
            return "$tag，$secPart"
        }
        return $(if ($secPart -ne '-') { $secPart } else { '-' })
    }
    if ($raw -match '^(TEST_OK|TEST_FAILED)\s+(\d+/\d+)\s+skipped=(\d+)\s+wall=(\d+s)') {
        $prefix = if ($Matches[1] -eq 'TEST_FAILED') { 'TEST_FAILED ' } else { '' }
        return "$prefix$($Matches[2])，$($Matches[4])"
    }
    if ($raw -match '^(TEST_OK|TEST_FAILED)\s+exit=(\d+)\s+wall=(\d+s)') {
        return "$($Matches[1]) exit=$($Matches[2])，$($Matches[3])"
    }
    if ($raw -match '^TEST_TIMEOUT\s+wall=(\d+s)') {
        return "TEST_TIMEOUT，$($Matches[1])"
    }
    ($raw.Replace('|', '；') -replace '\r?\n', ' ')
}

function Get-Allow {
    # 任务卡里 ```allow 代码块的内容：每行一个仓库相对路径，可以用 *，# 开头的行是注释
    if (-not (Test-Path -LiteralPath $card)) { throw "没有任务卡 $card" }
    $allow = [System.Collections.Generic.List[string]]::new()
    $inBlock = $false
    foreach ($line in Get-Content -LiteralPath $card -Encoding utf8) {
        $t = $line.Trim()
        if (-not $inBlock) { if ($t -eq '```allow') { $inBlock = $true }; continue }
        if ($t.StartsWith('```')) { break }
        if ($t -and -not $t.StartsWith('#')) { $allow.Add($t.Replace('\', '/')) }
    }
    if ($allow.Count -eq 0) { throw ('任务卡 ' + $card + ' 里没有 ```allow 代码块，或者它是空的') }
    $allow
}

function Test-Allowed([string]$File, [string[]]$Allow) {
    foreach ($p in $Allow) { if ($File -like $p) { return $true } }
    $false
}

function Get-TestNameCounts([string[]]$Lines, [regex]$Pattern) {
    $counts = [System.Collections.Generic.Dictionary[string, int]]::new([StringComparer]::Ordinal)
    foreach ($m in ($Lines | Select-String -Pattern $Pattern)) {
        $match = $m.Matches[0]
        $cap = $match.Groups | Select-Object -Skip 1 | Where-Object { $_.Success -and $_.Value -ne '' } | Select-Object -First 1
        $name = if ($cap) { $cap.Value } else { $match.Value }
        $prev = 0
        $null = $counts.TryGetValue($name, [ref]$prev)
        $counts[$name] = $prev + 1
    }
    $counts
}

function Get-CountDiffNames(
    [System.Collections.Generic.Dictionary[string, int]]$Expected,
    [System.Collections.Generic.Dictionary[string, int]]$Actual
) {
    $diff = [System.Collections.Generic.List[string]]::new()
    foreach ($entry in ($Expected.GetEnumerator() | Sort-Object Key)) {
        $actualCount = 0
        $null = $Actual.TryGetValue($entry.Key, [ref]$actualCount)
        if ($actualCount -lt $entry.Value) {
            $delta = $entry.Value - $actualCount
            $diff.Add($(if ($entry.Value -gt 1) { "$($entry.Key)(x$delta)" } else { $entry.Key }))
        }
    }
    $diff
}

function Get-TrimmedAssertCounts([string[]]$Lines, [regex]$Pattern) {
    $counts = [System.Collections.Generic.Dictionary[string, int]]::new([StringComparer]::Ordinal)
    $total = 0
    foreach ($line in $Lines) {
        if ($null -ne $line -and $Pattern.IsMatch($line)) {
            $key = $line.Trim()
            $prev = 0
            $null = $counts.TryGetValue($key, [ref]$prev)
            $counts[$key] = $prev + 1
            $total++
        }
    }
    [pscustomobject]@{ Counts = $counts; Total = $total }
}

function Get-MissingCount(
    [System.Collections.Generic.Dictionary[string, int]]$Expected,
    [System.Collections.Generic.Dictionary[string, int]]$Actual
) {
    $missing = 0
    foreach ($entry in $Expected.GetEnumerator()) {
        $actualCount = 0
        $null = $Actual.TryGetValue($entry.Key, [ref]$actualCount)
        if ($actualCount -lt $entry.Value) {
            $missing += ($entry.Value - $actualCount)
        }
    }
    $missing
}

function Get-MatchingLineCount([string[]]$Lines, [regex]$Pattern) {
    $count = 0
    foreach ($line in $Lines) {
        if ($null -ne $line -and $Pattern.IsMatch($line)) { $count++ }
    }
    $count
}

function Format-AssertDiffGroup(
    [string]$Label,
    [string]$Prefix,
    [System.Collections.Generic.Dictionary[string, int]]$Primary,
    [System.Collections.Generic.Dictionary[string, int]]$Other
) {
    $items = [System.Collections.Generic.List[object]]::new()
    foreach ($entry in ($Primary.GetEnumerator() | Sort-Object Key)) {
        $otherCount = 0
        $null = $Other.TryGetValue($entry.Key, [ref]$otherCount)
        if ($otherCount -lt $entry.Value) {
            $delta = $entry.Value - $otherCount
            $suffix = if ($entry.Value -gt 1) { "(x$delta)" } else { '' }
            $items.Add([pscustomobject]@{ Body = $entry.Key; Suffix = $suffix; Delta = $delta })
        }
    }
    $lines = [System.Collections.Generic.List[string]]::new()
    if ($items.Count -eq 0) {
        $lines.Add("  ${Label}：无")
        return $lines
    }
    $lines.Add("  ${Label}：")
    $shown = [Math]::Min(10, $items.Count)
    for ($i = 0; $i -lt $shown; $i++) {
        $item = $items[$i]
        $full = "${Prefix}$($item.Body)$($item.Suffix)"
        if ($full.Length -gt 200) {
            $maxBody = [Math]::Max(0, 200 - $Prefix.Length - $item.Suffix.Length - 1)
            $full = "${Prefix}$($item.Body.Substring(0, $maxBody))…$($item.Suffix)"
        }
        $lines.Add($full)
    }
    if ($items.Count -gt 10) {
        $remaining = 0
        for ($i = 10; $i -lt $items.Count; $i++) { $remaining += $items[$i].Delta }
        $lines.Add("  ……还有 $remaining 行")
    }
    $lines
}

function Format-AssertDiffDetailLines(
    [System.Collections.Generic.Dictionary[string, int]]$OldCounts,
    [System.Collections.Generic.Dictionary[string, int]]$NewCounts
) {
    $lines = [System.Collections.Generic.List[string]]::new()
    foreach ($ln in (Format-AssertDiffGroup '消失的旧断言' '  - ' $OldCounts $NewCounts)) { $lines.Add($ln) }
    foreach ($ln in (Format-AssertDiffGroup '新增的断言' '  + ' $NewCounts $OldCounts)) { $lines.Add($ln) }
    $lines
}

function Invoke-TrackedTestRenameScan(
    [string[]]$Changed,
    [string[]]$Deleted,
    [bool]$CollectOnly
) {
    $problems = [System.Collections.Generic.List[string]]::new()
    $problemDetails = @{}
    $notes = [System.Collections.Generic.List[string]]::new()
    $renamed = [System.Collections.Generic.List[string]]::new()
    $trackedTests = @($Changed | Where-Object { $testFileRegex.IsMatch($_) -and $Deleted -notcontains $_ })
    foreach ($f in $trackedTests) {
        $old = @(Invoke-Git @('-C', $wt, 'show', "HEAD:$f"))
        $new = @(Get-Content -LiteralPath (Join-Path $wt $f) -Encoding utf8 | Where-Object { $null -ne $_ })
        $oldCounts = Get-TestNameCounts $old $testNameRegex
        $newCounts = Get-TestNameCounts $new $testNameRegex
        $gone = Get-CountDiffNames $oldCounts $newCounts
        $added = Get-CountDiffNames $newCounts $oldCounts
        $oldSkips = Get-MatchingLineCount $old $testSkipRegex
        $newSkips = Get-MatchingLineCount $new $testSkipRegex
        $skipAdded = $newSkips - $oldSkips
        if (-not $CollectOnly -and $skipAdded -gt 0) {
            $problems.Add("TEST_SKIPPED ${f}：新增 $skipAdded 处")
        }

        if ($null -ne $testAssertRegex) {
            $oldAsserts = Get-TrimmedAssertCounts $old $testAssertRegex
            $newAsserts = Get-TrimmedAssertCounts $new $testAssertRegex
            $missingAsserts = Get-MissingCount $oldAsserts.Counts $newAsserts.Counts
            if ($gone.Count) {
                if ($oldAsserts.Total -gt 0 -and $missingAsserts -eq 0) {
                    # 本文件同时新增跳过时不误报为安全改名（含 -Force 收集改名时）
                    if ($skipAdded -le 0) {
                        $addedText = if ($added.Count) { $added -join ', ' } else { '无' }
                        $msg = "TEST_RENAMED ${f}：去掉 $($gone -join ', ')；新增 ${addedText}；旧断言 $($oldAsserts.Total) 行都在"
                        $notes.Add($msg)
                        $renamed.Add($msg)
                    }
                } elseif (-not $CollectOnly) {
                    if ($oldAsserts.Total -eq 0) {
                        $problems.Add("TEST_REMOVED ${f}：$($gone -join ', ')（旧版没有匹配 assert_pattern 的断言行，认不出改名）")
                    } else {
                        $pIdx = $problems.Count
                        $problems.Add("TEST_REMOVED ${f}：$($gone -join ', ')（少了 $missingAsserts 行旧断言）")
                        $problemDetails[$pIdx] = @(Format-AssertDiffDetailLines $oldAsserts.Counts $newAsserts.Counts)
                    }
                }
            } elseif (-not $CollectOnly -and $missingAsserts -gt 0) {
                $notes.Add("NOTE ${f} 少了 $missingAsserts 行旧断言，请审查看有没有改写或放宽")
                foreach ($dLine in (Format-AssertDiffDetailLines $oldAsserts.Counts $newAsserts.Counts)) { $notes.Add($dLine) }
            }
        } elseif (-not $CollectOnly -and $gone.Count) {
            $problems.Add("TEST_REMOVED ${f}：$($gone -join ', ')（没配 assert_pattern，认不出改名）")
        }
    }
    [pscustomobject]@{ Problems = $problems; ProblemDetails = $problemDetails; Notes = $notes; Renamed = $renamed }
}

function Expand-TestTokens([string]$Text, [string]$PyPath) {
    if ($Text.Contains('{{PYTHON}}') -and -not $PyPath) {
        throw "$crewFile 缺少 python 字段（test_command 引用了 {{PYTHON}}）"
    }
    $res = $Text.Replace('{{WT}}', $wt).Replace('{{PYTHON}}', $PyPath).Replace('{{REPO}}', $Repo)
    $res.Replace('{{ROOT}}', $Root).Replace('{{TASK}}', $Task).Replace('{{BRANCH}}', $branch).Replace('{{MAIN_BRANCH}}', $mainBranch)
}

function Invoke-Check([string]$Label, [ValidateSet('scope', 'readonly', 'refs')][string]$Mode = 'scope') {
    # scope：开发跑完；readonly：审查跑完或压缩前，什么都不许改；refs：只查主分支、HEAD 和分支
    $s = Read-State
    $problems = [System.Collections.Generic.List[string]]::new()
    $notes = [System.Collections.Generic.List[string]]::new()
    $master = @(Invoke-Git @('-C', $Repo, 'rev-parse', "refs/heads/$mainBranch"))[0]
    if ($master -ne $s.base) { $problems.Add("MASTER_MOVED $mainBranch 现在是 $master，任务开始时是 $($s.base)") }
    $head = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD'))[0]
    if ($head -ne $s.head) { $problems.Add("HEAD_MOVED HEAD 是 $head，应当停在 $($s.head)") }
    $cur = @(Invoke-Git @('-C', $wt, 'rev-parse', '--abbrev-ref', 'HEAD'))[0]
    if ($cur -ne $branch) { $problems.Add("WRONG_BRANCH 当前是 $cur，应当是 $branch") }

    $changed   = @(Invoke-Git @('-C', $wt, 'diff', '--name-only', 'HEAD'))
    $deleted   = @(Invoke-Git @('-C', $wt, 'diff', '--name-only', '--diff-filter=D', 'HEAD'))
    $untracked = @(Invoke-Git @('-C', $wt, 'ls-files', '--others', '--exclude-standard'))
    $all       = @($changed) + @($untracked)
    $present   = @($all | Where-Object { $deleted -notcontains $_ })
    $skipTestTag = ''
    $renamed = [System.Collections.Generic.List[string]]::new()
    $problemDisplay = [System.Collections.Generic.List[string]]::new()
    $scanDetails = @{}
    if ($Mode -eq 'readonly') {
        foreach ($f in $all) { $problems.Add("CHANGED $f（这一步不许有任何改动）") }
    } elseif ($Mode -eq 'scope') {
        $allow = @(Get-Allow)
        foreach ($f in $all) { if (-not (Test-Allowed $f $allow)) { $problems.Add("OUT_OF_SCOPE $f") } }
        foreach ($f in $deleted) { $problems.Add("DELETED $f") }
        foreach ($f in @($present | Where-Object { $_ -match $textFile })) {
            $bytes = [IO.File]::ReadAllBytes((Join-Path $wt $f))
            # 若仓库启用了 .gitattributes eol=lf，提交时会自动转成 LF，所以 CRLF 只提示，不拦
            if ([Array]::IndexOf($bytes, [byte]13) -ge 0) { $notes.Add("NOTE CRLF $f（若配置了 eol=lf，提交时会转成 LF）") }
            if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) { $problems.Add("BOM $f") }
        }
        if ($hasTestRules) {
            $scan = Invoke-TrackedTestRenameScan -Changed $changed -Deleted $deleted -CollectOnly $false
            $scanOffset = $problems.Count
            foreach ($p in $scan.Problems) { $problems.Add($p) }
            foreach ($k in $scan.ProblemDetails.Keys) { $scanDetails[$scanOffset + $k] = $scan.ProblemDetails[$k] }
            foreach ($n in $scan.Notes) { $notes.Add($n) }
            foreach ($rItem in $scan.Renamed) { $renamed.Add($rItem) }
        } else {
            $notes.Add('NOTE 未配置 test_rules，跳过删测试检查')
            $skipTestTag = ' [跳过删测试检查：未配置 test_rules]'
        }
    } elseif ($Mode -eq 'refs' -and $hasTestRules -and $null -ne $testAssertRegex) {
        $scan = Invoke-TrackedTestRenameScan -Changed $changed -Deleted $deleted -CollectOnly $true
        foreach ($n in $scan.Notes) { $notes.Add($n) }
        foreach ($rItem in $scan.Renamed) { $renamed.Add($rItem) }
    }
    $hintKeys = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    $hints = [System.Collections.Generic.List[string]]::new()
    for ($i = 0; $i -lt $problems.Count; $i++) {
        $pLine = $problems[$i]
        $problemDisplay.Add($pLine)
        if ($scanDetails.ContainsKey($i)) {
            foreach ($dLine in $scanDetails[$i]) { $problemDisplay.Add($dLine) }
        }
        if ($pLine -match '^(TEST_REMOVED|TEST_SKIPPED) ') {
            if ($hintKeys.Add('test_removed_or_skipped')) { $hints.Add('处理：核实测试覆盖还在，就用 snapshot -Force；不在就交开发补回') }
        } elseif ($pLine.StartsWith('DELETED ')) {
            if ($hintKeys.Add('deleted')) { $hints.Add('处理：任务卡要求删除或移动的，核对后用 snapshot -Force；不是的交开发恢复') }
        } elseif ($pLine.StartsWith('OUT_OF_SCOPE ')) {
            if ($hintKeys.Add('out_of_scope')) { $hints.Add('处理：任务卡漏写的，先改卡的 allow 再重跑；不该改的交开发撤回') }
        }
    }
    $stat = (@(Invoke-Git @('-C', $wt, 'diff', '--shortstat', 'HEAD')) -join ' ').Trim()
    $summary = "$Label changed=$($changed.Count) untracked=$($untracked.Count)" + $(if ($stat) { " ($stat)" } else { '' }) + $skipTestTag
    $checkSummary = if ($problems.Count) { "CHECK_FAILED $($problems.Count)" } else { 'CHECK_OK' }
    $verdict = "$checkSummary $summary"
    $display = @($problemDisplay) + @($notes) + @($verdict) + @($hints)
    New-Item -ItemType Directory -Force -Path (Join-Path $dir 'checks') | Out-Null
    (@($display) + "changed: $($changed -join ', ')" + "untracked: $($untracked -join ', ')") |
        Set-Content -LiteralPath (Join-Path $dir "checks\$Label.txt") -Encoding utf8NoBOM
    [pscustomobject]@{ Ok = ($problems.Count -eq 0); Lines = $display; Renamed = @($renamed); Summary = $checkSummary }
}

try {
    $taskIds = @($Task -split ',' | ForEach-Object { $_.Trim() })
    if ($Command -ne 'status' -and $taskIds.Count -gt 1) {
        throw "$Command 只接受单个任务号，收到多个：$Task"
    }
    if ($Command -ne 'dispatch' -and ($Model -or $Effort)) { throw '-Model 和 -Effort 只用于 dispatch' }
    if ($Command -ne 'dispatch' -and $PSBoundParameters.ContainsKey('ResumeFrom')) { throw '-ResumeFrom 只用于 dispatch' }
    if (-not (Test-Path -LiteralPath $crewFile)) {
        throw "缺少项目配置文件 $crewFile：请先在工具目录创建 crew.json（可用 init.ps1 生成），或用 -Root 指定工具目录"
    }
    try {
        $crew = Get-Content -LiteralPath $crewFile -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
    } catch {
        throw "无法解析 ${crewFile}：$($_.Exception.Message)"
    }
    if ($crew -isnot [hashtable]) { throw "$crewFile 必须是 JSON 对象" }

    if ($Repo) {
        $Repo = Resolve-Abs $Repo $origCwd
    } else {
        $repoCfg = [string]$crew.repo
        if (-not $repoCfg -or -not $repoCfg.Trim()) { throw "$crewFile 缺少 repo 字段，且未传 -Repo" }
        $Repo = Resolve-Abs $repoCfg.Trim() $Root
    }

    if ($crew.ContainsKey('main_branch') -and $null -ne $crew.main_branch) {
        $mainBranch = ([string]$crew.main_branch).Trim()
        if (-not $mainBranch) { throw "$crewFile 的 main_branch 不能为空" }
    } else {
        $mainBranch = 'master'
    }

    $py = ''
    if ($crew.ContainsKey('python') -and $null -ne $crew.python) {
        $py = ([string]$crew.python).Trim()
        if ($py -and -not [IO.Path]::IsPathRooted($py) -and ($py.Contains('\') -or $py.Contains('/'))) {
            $py = Resolve-Abs $py $Root
        }
    }

    $rules = if ($crew.ContainsKey('rules') -and $null -ne $crew.rules) { ([string]$crew.rules).Trim() } else { '' }
    $testCommand = $crew.test_command
    $testTimeoutSeconds = 1200
    if ($crew.ContainsKey('test_timeout_seconds')) {
        $rawTimeout = $crew['test_timeout_seconds']
        $maxTimeoutSec = [int]([int]::MaxValue / 1000)
        if (
            $null -eq $rawTimeout -or
            $rawTimeout -is [bool] -or
            ($rawTimeout -isnot [int] -and $rawTimeout -isnot [long] -and $rawTimeout -isnot [byte] -and $rawTimeout -isnot [int16]) -or
            $rawTimeout -le 0 -or
            $rawTimeout -gt $maxTimeoutSec
        ) {
            throw "$crewFile 的 test_timeout_seconds 必须是正整数（不超过 $maxTimeoutSec）"
        }
        $testTimeoutSeconds = [int]$rawTimeout
    }

    $defaultSkipPattern = '^\s*(?:@(?:unittest\.skip\w*\b|skip(?:If|Unless)?\s*\()|@?pytest\.mark\.skip\w*\b|pytestmark\s*=\s*(?:[\[\(][^\r\n]*?)?pytest\.mark\.skip\w*\b|(?:(?:def|if|elif|else)\b[^:\r\n]*:\s*)?(?:self\.skipTest|pytest\.skip)\s*\(|(?:it|test|describe)(?:\.concurrent)?\.skip\w*\b|x(?:it|test|describe)(?:\.each)?\s*\()'
    $hasTestRules = $false
    [regex]$testFileRegex = $null
    [regex]$testNameRegex = $null
    [regex]$testAssertRegex = $null
    [regex]$testSkipRegex = $null
    if ($crew.ContainsKey('test_rules') -and $null -ne $crew.test_rules) {
        if ($crew.test_rules -isnot [hashtable]) { throw "$crewFile 的 test_rules 必须是 JSON 对象" }
        $fp = if ($crew.test_rules.ContainsKey('file_pattern') -and $null -ne $crew.test_rules.file_pattern) { [string]$crew.test_rules.file_pattern } else { '' }
        $np = if ($crew.test_rules.ContainsKey('name_pattern') -and $null -ne $crew.test_rules.name_pattern) { [string]$crew.test_rules.name_pattern } else { '' }
        $ap = if ($crew.test_rules.ContainsKey('assert_pattern') -and $null -ne $crew.test_rules.assert_pattern) { [string]$crew.test_rules.assert_pattern } else { '' }
        $sp = if ($crew.test_rules.ContainsKey('skip_pattern') -and $null -ne $crew.test_rules.skip_pattern) { [string]$crew.test_rules.skip_pattern } else { '' }
        if ($fp -or $np) {
            if (-not $fp -or -not $np) { throw "$crewFile 的 test_rules 需要同时配置 file_pattern 和 name_pattern" }
            try {
                $testFileRegex = [regex]::new($fp)
                $testNameRegex = [regex]::new($np)
                if ($ap) { $testAssertRegex = [regex]::new($ap, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase) }
                $testSkipRegex = [regex]::new($(if ($sp) { $sp } else { $defaultSkipPattern }))
            } catch {
                throw "$crewFile 的 test_rules 正则表达式无效：$($_.Exception.Message)"
            }
            $hasTestRules = $true
        }
    }

    if ($Command -in @('start', 'run', 'dispatch', 'collect', 'accept', 'test', 'snapshot', 'squash')) { $null = Get-LockWaitMs }

    switch ($Command) {
    'start' {
        if (Test-Path -LiteralPath $wt) { throw "$wt 已经存在" }
        if (Test-Path -LiteralPath $stateFile) { throw "$stateFile 已经存在" }
        if (@(Invoke-Git @('-C', $Repo, 'branch', '--list', $branch)).Count) { throw "分支 $branch 已经存在" }
        $base = @(Invoke-Git @('-C', $Repo, 'rev-parse', "refs/heads/$mainBranch"))[0]
        $baseTree = Get-CommitTree $Repo $base
        $currentCmdHash = Get-TestCommandHash $testCommand $py
        $baseTestedRef = ''
        $tasksRoot = Join-Path $Root 'tasks'
        if ($baseTree -and $currentCmdHash -and (Test-Path -LiteralPath $tasksRoot -PathType Container)) {
            foreach ($otherDir in (Get-ChildItem -LiteralPath $tasksRoot -Directory | Sort-Object Name)) {
                if ($otherDir.Name -eq $Task) { continue }
                $otherStateFile = Join-Path $otherDir.FullName 'state.json'
                if (-not (Test-Path -LiteralPath $otherStateFile -PathType Leaf)) { continue }
                $os = $null
                try { $os = Read-StateFrom $otherStateFile } catch { $os = $null }
                if ($os -is [System.Collections.IDictionary] -and $os.Contains('tests') -and $os.tests -is [System.Collections.IDictionary]) {
                    foreach ($tName in $os.tests.Keys) {
                        if (Test-IsQualifyingTest $os.tests[$tName] $baseTree $currentCmdHash) {
                            $baseTestedRef = "$($otherDir.Name)/$tName"
                            break
                        }
                    }
                }
                if ($baseTestedRef) { break }
            }
        }
        foreach ($d in 'logs', 'checks', 'prompts') { New-Item -ItemType Directory -Force -Path (Join-Path $dir $d) | Out-Null }
        Invoke-Git @('-C', $Repo, 'worktree', 'add', '-b', $branch, $wt, $base) | Out-Null
        Update-State -CreateNew -Mutate {
            param($latestState)
            $latestState.task = $Task
            $latestState.base = $base
            $latestState.head = $base
            $latestState.snapshots = @()
            $latestState.sessions = [ordered]@{}
        }
        if (-not (Test-Path -LiteralPath $card)) { Copy-Item -LiteralPath (Join-Path $templates 'task-card.md') -Destination $card }
        "STARTED $Task base=$($base.Substring(0, 7)) worktree=$wt"
        if ($baseTestedRef) { "BASE_TESTED $baseTestedRef" } else { 'BASE_UNTESTED' }
        '下一步：填好任务卡（含 ```allow 代码块）' + $card + '，再用 test -Name base 记下基线结果'
    }
    'prompt' {
        Need $Template '-Template'
        Need $Name '-Name'
        $s = Read-State
        $tplPath = Join-Path $templates "$Template.md"
        if (-not (Test-Path -LiteralPath $tplPath)) { throw "没有模板 $tplPath" }
        $text = Get-Content -LiteralPath $tplPath -Raw -Encoding utf8
        if (-not [string]::IsNullOrWhiteSpace($Extra)) {
            $candidate = $Extra.Trim()
            $invalidChars = [IO.Path]::GetInvalidPathChars()
            $hasBadChars = ($candidate.IndexOfAny($invalidChars) -ge 0) -or ($candidate -match '[\r\n*?<>|]')
            if (-not $hasBadChars -and $candidate.Length -le 1024) {
                $isExistingFile = $false
                try {
                    $extraPath = Resolve-Abs $candidate $origCwd
                    $isExistingFile = Test-Path -LiteralPath $extraPath -PathType Leaf
                } catch {
                    $isExistingFile = $false
                }
                if ($isExistingFile) {
                    throw "-Extra 收的是正文，不能直接传已存在的文件路径 $candidate`n处理：从文件读正文请用 -Extra (Get-Content -Raw -Encoding utf8 $(Quote-PsSingle $candidate)).Trim()"
                }
            }
        }
        if ($Extra -and -not $text.Contains('{{EXTRA}}')) { throw "模板 $Template 没有 {{EXTRA}} 占位，-Extra 会被丢掉" }
        if ($Template -eq 'rereview' -and [string]::IsNullOrWhiteSpace($Extra)) {
            throw "复审模板 rereview 需要 -Extra 写明分诊说明（审查员从提示词里看不出来的事；没有要补充的就写「无补充」）"
        }
        $snaps = @(if ($s.Contains('snapshots') -and $null -ne $s.snapshots) { $s.snapshots })
        $latestRevForPrev = (Get-ReviewEntryInfo $s).Latest
        $prevFromReview = if ($null -ne $latestRevForPrev) { Get-DictField $latestRevForPrev.Run 'head' '' } else { '' }
        $prevSha = if ($prevFromReview) { $prevFromReview } elseif ($snaps.Count -ge 2) { [string]$snaps[-2].sha } else { [string]$s.base }
        $renamedSource = @(if ($Template -eq 'rereview') {
            if ($snaps.Count -gt 0) {
                $prevSnapIdx = -1
                for ($i = $snaps.Count - 1; $i -ge 0; $i--) {
                    if ($snaps[$i] -is [System.Collections.IDictionary] -and (Get-DictField $snaps[$i] 'sha' '') -ceq $prevSha) {
                        $prevSnapIdx = $i
                        break
                    }
                }
                if ($prevSnapIdx -ge 0) {
                    if ($prevSnapIdx -lt ($snaps.Count - 1)) { $snaps[($prevSnapIdx + 1)..($snaps.Count - 1)] }
                } elseif ($prevSha -ceq ([string]$s.base)) {
                    $snaps
                } else {
                    $afterShas = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
                    $headForRange = [string]$s.head
                    if ($prevSha -and $headForRange -and (Test-Path -LiteralPath $wt -PathType Container)) {
                        try {
                            foreach ($revSha in @(Invoke-Git @('-C', $wt, 'rev-list', "$prevSha..$headForRange"))) {
                                if ($revSha) { $null = $afterShas.Add($revSha.Trim()) }
                            }
                        } catch { }
                    }
                    $snaps | Where-Object { $_ -is [System.Collections.IDictionary] -and $afterShas.Contains((Get-DictField $_ 'sha' '')) }
                }
            }
        } else {
            $snaps
        })
        $renamedLines = @(foreach ($snap in $renamedSource) {
            if ($snap -is [System.Collections.IDictionary] -and $snap.Contains('renamed') -and $null -ne $snap.renamed) {
                @($snap.renamed | Where-Object { $_ })
            }
        })
        $renamedSection = if ($renamedLines.Count) {
            "`n`n【测试改名（仅核对文件内旧断言行未丢失；请逐个核对去掉的用例名：覆盖挪到了哪里、语义是否等价，「新增 无」的要特别查是不是真删）】`n" + (($renamedLines | ForEach-Object { "- $_" }) -join "`n")
        } else {
            ''
        }
        $values = [ordered]@{
            RULES = $rules.Replace('{{WT}}', $wt)
            TASK = $Task; WT = $wt; BRANCH = $branch; BASE = $s.base; HEAD = $s.head
            PREV = $prevSha
            N = $Round; IDS = $Ids; EXTRA = $Extra; RENAMED_TESTS = $renamedSection
        }
        foreach ($k in $standardSections.Keys) {
            if ($text.Contains("{{$k}}")) { $values[$k] = Get-StandardSection $standardSections[$k] }
        }
        if ($text.Contains('{{CARD}}')) {
            if (-not (Test-Path -LiteralPath $card)) { throw "模板要用任务卡，但没有 $card" }
            $values.CARD = (Get-Content -LiteralPath $card -Raw -Encoding utf8).Trim()
        }
        if ($text.Contains('{{ITEMS}}')) {
            Need $Items '-Items <问题清单文件>'
            $itemsPath = Resolve-Abs $Items $origCwd
            try {
                $values.ITEMS = (Get-Content -LiteralPath $itemsPath -Raw -Encoding utf8).Trim()
            } catch {
                if (-not (Test-Path -LiteralPath $itemsPath -PathType Leaf)) {
                    throw "$($_.Exception.Message)`n处理：相对路径从当前目录算，应写成 tasks\$Task\<文件>"
                }
                throw
            }
        }
        $unknown = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
        $text = [regex]::Replace($text, '\{\{([A-Z_]+)\}\}', [System.Text.RegularExpressions.MatchEvaluator]{
            param($m)
            $k = $m.Groups[1].Value
            if (-not $values.Contains($k)) {
                $null = $unknown.Add($m.Value)
                return $m.Value
            }
            $v = [string]$values[$k]
            if (-not $v -and $k -notin @('EXTRA', 'RENAMED_TESTS')) {
                $hint = switch ($k) {
                    'N'   { "`n处理：请传 -Round <轮次>" }
                    'IDS' { "`n处理：请传 -Ids <问题编号>" }
                    default { '' }
                }
                throw "模板里的 {{$k}} 没有给值$hint"
            }
            $v
        })
        if ($unknown.Count) { throw "模板里还有不认识的占位符：$((@($unknown) | Sort-Object) -join ' ')" }
        if ($text.Length -ge 30000) { throw "提示词有 $($text.Length) 个字符，超过 30000（命令行长度的上限）" }
        $out = Join-Path $dir "prompts\$Name.md"
        Set-Content -LiteralPath $out -Value $text -Encoding utf8NoBOM -NoNewline
        "PROMPT $out chars=$($text.Length)"
    }
    'run' {
        Need $Name '-Name'
        if (-not $py) { throw "$crewFile 缺少 python 字段" }
        $s = Read-State
        $prompt = Get-PromptPath
        Assert-ReadyToRun $s
        $role = (Get-Role $Runner $Role).ToLowerInvariant()
        if ($role -eq 'review') { Assert-ReviewPromptFresh $prompt ([string]$s.head) $Name }
        $headSha = [string]$s.head
        $headTree = Get-CommitTree $wt $headSha
        $log = Join-Path $dir "logs\$Name.log"
        $exitFile = Join-Path $dir "logs\$Name.exit"
        if (Test-Path -LiteralPath $exitFile) { throw "$exitFile 已经存在：换一个 -Name" }
        $mode = if ($role -eq 'review') { 'read' } else { 'write' }
        $session = ''
        if ($Resume) {
            $session = [string]$s.sessions[$Runner]
            if (-not $session) { throw "state.json 里没有 $Runner 的会话号，不能 -Resume" }
        }
        $delegatePath = Resolve-Abs $Delegate $origCwd
        $dArgs = @('-NoProfile', '-File', $delegatePath, '-Runner', $Runner, '-Mode', $mode, '-Workspace', $wt,
                   '-PromptFile', $prompt, '-GuardMinutes', [string]$GuardMinutes)
        if ((Get-Command -Name $delegatePath).Parameters.ContainsKey('Root')) { $dArgs += @('-Root', $Root) }
        if ($session) { $dArgs += @('-Session', $session) }
        $startedAt = (Get-Date).ToUniversalTime().ToString('o')
        $pendingRecord = [ordered]@{
            runner       = $Runner
            role         = $role
            head         = $headSha
            tree         = $headTree
            started      = $startedAt
            collected_ok = $false
        }
        Update-State -Mutate {
            param($latestState)
            if (-not $latestState.Contains('runs') -or $latestState.runs -isnot [System.Collections.IDictionary]) {
                $latestState.runs = [ordered]@{}
            }
            $latestState.runs[$Name] = $pendingRecord
        }
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        Push-Location -LiteralPath $Root
        try {
            & pwsh @dArgs *> $log
            $code = $LASTEXITCODE
        } finally {
            Pop-Location
        }
        $secs = [int]$sw.Elapsed.TotalSeconds
        "exit=$code seconds=$secs" | Set-Content -LiteralPath $exitFile -Encoding utf8NoBOM

        $runTxt = Join-Path $dir "checks\$Name.run.txt"
        $delegateConfig = Join-Path $Root 'oil-delegate\config.json'
        $pArgs = @('-I', '-X', 'utf8', (Join-Path $PSScriptRoot 'parse_run.py'), '--log', $log,
                   '--exit-file', $exitFile, '--runner', $Runner, '--mode', $mode, '--config', $delegateConfig)
        if ($session) { $pArgs += @('--session', $session) }
        & $py @pArgs > $runTxt
        $runOk = ($LASTEXITCODE -eq 0)
        $parsed = @(Get-Content -LiteralPath $runTxt -Encoding utf8)
        function Get-Field([string]$Key) {
            $m = @($parsed | Where-Object { $_.StartsWith("$Key=") })
            if ($m.Count) { $m[0].Substring($Key.Length + 1) } else { '' }
        }
        $sid = Get-Field 'session_id'
        $rv = Get-Field 'review_verdict'
        $endedAt = (Get-Date).ToUniversalTime().ToString('o')
        if ($runOk) {
            "$($parsed[-1]) $Runner ${secs}s session=$sid" + $(if ($rv) { " review=$rv" } else { '' })
            "  output: $(Get-Field 'output_path')"
        } else {
            $parsed
        }
        $r = Invoke-Check -Label $Name -Mode $(if ($role -eq 'review') { 'readonly' } else { 'scope' })
        $r.Lines
        $collectOk = ($runOk -and $r.Ok -and ($role -ne 'review' -or $rv -in @('PASS', 'NEEDS_CHANGES')))
        $runRecord = [ordered]@{
            runner       = $Runner
            role         = $role
            head         = $headSha
            tree         = $headTree
            started      = $startedAt
            ended        = $endedAt
            seconds      = $secs
            collected_ok = $collectOk
            check        = $r.Summary
        }
        if ($sid -and $sid -ne 'None') { $runRecord.session = $sid }
        if ($role -eq 'review' -and $rv) { $runRecord.verdict = $rv }
        Update-State -Mutate {
            param($latestState)
            if ($sid -and $sid -ne 'None') {
                if (-not $latestState.Contains('sessions') -or $latestState.sessions -isnot [System.Collections.IDictionary]) {
                    $latestState.sessions = [ordered]@{}
                }
                $latestState.sessions[$Runner] = $sid
            }
            if (-not $latestState.Contains('runs') -or $latestState.runs -isnot [System.Collections.IDictionary]) {
                $latestState.runs = [ordered]@{}
            }
            $latestState.runs[$Name] = $runRecord
        }
        if (-not ($runOk -and $r.Ok)) { exit 1 }
    }
    'dispatch' {
        Need $Name '-Name'
        $role = (Get-Role $Runner $Role).ToLowerInvariant()
        $agent = if ($Runner -eq 'codex') { 'codex' } else { 'antigravity' }
        $pinFile = Join-Path $Root 'oil-delegate\config.json'
        $pin = $null
        if (Test-Path -LiteralPath $pinFile) {
            try {
                $pin = Get-Content -LiteralPath $pinFile -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
            } catch {
                throw "无法解析 ${pinFile}：$($_.Exception.Message)"
            }
            if ($pin -isnot [hashtable]) { throw "$pinFile 必须是 JSON 对象" }
        }
        $pinModel = if ($pin -is [hashtable] -and $pin.runner_models -is [hashtable] -and $null -ne $pin.runner_models[$agent]) {
            ([string]$pin.runner_models[$agent]).Trim()
        } else { '' }
        $pinEffort = if ($pin -is [hashtable] -and $pin.runner_efforts -is [hashtable] -and $null -ne $pin.runner_efforts[$agent]) {
            ([string]$pin.runner_efforts[$agent]).Trim().ToLowerInvariant()
        } else { '' }
        $modelId = if ($Model) { $Model.Trim() } else { $pinModel }
        $effortLevel = if ($Effort) { $Effort.Trim().ToLowerInvariant() } else { $pinEffort }
        $title = "$Task-$Name"
        $prev = ''
        $oldWt = ''
        $sourceTask = if ($ResumeFrom) { $ResumeFrom } else { $Task }
        $crossTask = $sourceTask -ne $Task
        if ($Resume -or $ResumeFrom) {
            $srcFile = Join-Path $Root "tasks\$sourceTask\state.json"
            $src = if (Test-Path -LiteralPath $srcFile) { Read-StateFrom $srcFile }
            if ($src.orca.last -is [hashtable]) { $prev = [string]$src.orca.last[$Runner] }
            $previousRun = if ($prev -and $src.orca.runs -is [hashtable]) {
                $src.orca.runs.Values | Where-Object { $_.dispatch -ceq $prev } | Select-Object -First 1
            }
            $expected = [ordered]@{ role = $role; model = $modelId; effort = $effortLevel }
            $differences = [System.Collections.Generic.List[string]]::new()
            $modelHint = ''
            if (-not $previousRun) {
                $differences.Add("找不到派发记录（来源 dispatch='$prev'，本次 role='$role' model='$modelId' effort='$effortLevel'）")
            } else {
                foreach ($field in $expected.Keys) {
                    $value = $expected[$field]
                    $sourceValue = $previousRun[$field]
                    if (-not $previousRun.ContainsKey($field)) {
                        $differences.Add("$field 来源=<缺字段> 本次='$value'")
                    } elseif ($sourceValue -isnot [string] -or $sourceValue -cne $value) {
                        $differences.Add("$field 来源='$sourceValue' 本次='$value'")
                        if ($field -eq 'model' -and $sourceValue -is [string] -and $sourceValue) {
                            $modelHint = "；可加 -Model $(Quote-PsSingle $sourceValue) 续接原模型"
                        }
                    }
                }
            }
            if ($crossTask -and $role -eq 'review') { $differences.Add('跨卡续接只用于开发（来源和本次角色均须为 dev）') }
            if ($differences.Count) {
                "RESUME_REFUSED $Name $Runner 来源卡 $sourceTask：$($differences -join '；')。开新会话：去掉 -Resume/-ResumeFrom$(if ($differences.Count -eq 1) { $modelHint })"
                exit 1
            }
            $modelId = $previousRun.model
            $effortLevel = $previousRun.effort
            $oldWt = if ($crossTask) { Join-Path $Root "wt\$sourceTask" } else { [string]$previousRun.old_worktree }
        } elseif ($modelId -and $modelId -cne $pinModel) {
            $registered = if ($crew.models -is [hashtable]) { ,$crew.models[$Runner] }
            if ($registered -isnot [array] -or $modelId -cnotin $registered) {
                throw "-Model '$modelId' 未在 $crewFile 的 models.$Runner 中登记"
            }
        }
        if (-not $modelId) { throw "未配置 $agent 模型：请在 $pinFile 设置 runner_models.$agent 或传 -Model" }

        $s = if ($prev -and -not $crossTask) { $src } else { Read-State }
        $prompt = Get-PromptPath
        Assert-ReadyToRun $s
        if ($role -eq 'review') { Assert-ReviewPromptFresh $prompt ([string]$s.head) $Name }
        $headSha = [string]$s.head
        $headTree = Get-CommitTree $wt $headSha
        $receiptFile = Join-Path $dir "logs\$Name.dispatch.json"
        if (Test-Path -LiteralPath $receiptFile) { throw "$receiptFile 已经存在：换一个 -Name" }
        if ($prev) {
            if ($crossTask) {
                $body = Get-Content -LiteralPath $prompt -Raw -Encoding utf8
                $prompt = Join-Path $dir "logs\$Name.sent.md"
                $intro = "跨卡续接：先 cd 到新工作树 $wt。`n旧工作树 $oldWt 已作废，禁止再修改。`n行号可能漂移，请在新工作树中重新定位。`n`n"
                Set-Content -LiteralPath $prompt -Value ($intro + $body) -Encoding utf8NoBOM -NoNewline
            }
            $oArgs = @('orchestration', 'send', '--to', "dispatch:$prev", '--subject', $title, '--body-file', $prompt, '--json')
        } else {
            $oArgs = @('orchestration', 'worker-start', '--environment', 'local', '--spec-file', $prompt,
                       '--worktree', "path:$($wt.Replace('\', '/'))", '--agent', $agent, '--task-title', $title, '--json')
            if ($modelId) { $oArgs += @('--model', $modelId) }
            if ($effortLevel) { $oArgs += @('--effort', $effortLevel) }
        }
        $startedAt = (Get-Date).ToUniversalTime().ToString('o')
        $reply = Invoke-Orca $oArgs
        Set-Content -LiteralPath $receiptFile -Value $reply.Text -Encoding utf8NoBOM
        $res = if ($reply.Json -is [hashtable] -and $reply.Json.ok) { $reply.Json.result } else { $null }
        if ($reply.Code -ne 0 -or $null -eq $res -or -not $res.dispatchId) {
            $err = Get-OrcaError $reply
            "DISPATCH_FAILED $Name $Runner $err（回执 $receiptFile；不要自动重试，按 Orca 的提示处理）"
            if ($err -match 'selector_not_found') { '提示：仓库要先在 Orca 登记并显示外部工作树，见 references/orca.md「前提」' }
            exit 1
        }
        $id = [string]$res.dispatchId
        $runId = [string]$res.runId
        $runInfo = [ordered]@{
            runner = $Runner; role = $role; dispatch = $id; run = $runId
            head = $headSha; tree = $headTree
            started = $startedAt; model = $modelId; effort = $effortLevel
        }
        if ($prev) { $runInfo.resumed_from = $sourceTask }
        if ($oldWt) { $runInfo.old_worktree = $oldWt }
        Update-State -WriteFailedContext "dispatch $id" -Mutate {
            param($latestState)
            if (-not $latestState.Contains('orca') -or $latestState.orca -isnot [System.Collections.IDictionary]) {
                $latestState.orca = [ordered]@{ last = [ordered]@{}; runs = [ordered]@{} }
            } else {
                if (-not $latestState.orca.Contains('last') -or $latestState.orca.last -isnot [System.Collections.IDictionary]) {
                    $latestState.orca.last = [ordered]@{}
                }
                if (-not $latestState.orca.Contains('runs') -or $latestState.orca.runs -isnot [System.Collections.IDictionary]) {
                    $latestState.orca.runs = [ordered]@{}
                }
            }
            $latestState.orca.last[$Runner] = $id
            $latestState.orca.runs[$Name] = $runInfo
        }
        "DISPATCHED $Name $Runner dispatch=$id run=$runId" + $(if ($prev) { " resumed_from=$prev" } else { '' })
        "下一步：结束本轮，等 Orca 唤醒后运行 collect -Name $Name"
    }
    'collect' {
        Need $Name '-Name'
        $s = Read-State
        $info = if ($s.Contains('orca') -and $s.orca.runs.Contains($Name)) { $s.orca.runs[$Name] } else { $null }
        if (-not $info) { throw "state.json 里没有 $Name 的 Orca dispatch：先 dispatch" }
        $id = [string]$info.dispatch
        $rnr = [string]$info.runner
        $role = Get-Role $rnr $(if ($info.Contains('role')) { [string]$info.role } else { '' })
        $inbox = Invoke-Orca @('orchestration', 'inbox', '--run', [string]$info.run, '--limit', '500', '--full', '--json')
        if ($inbox.Code -ne 0 -or -not ($inbox.Json -is [hashtable] -and $inbox.Json.ok)) { throw "读不了 Orca 收件箱：$(Get-OrcaError $inbox)" }
        $mine = @($inbox.Json.result.messages | Where-Object { (Get-MessagePayload $_).dispatchId -eq $id } |
                  Sort-Object { [long]$_.sequence })
        $done = @($mine | Where-Object { $_.type -eq 'worker_done' }) | Select-Object -Last 1
        if (-not $done) {
            $other = @($mine | ForEach-Object { $_.type } | Sort-Object -Unique)
            "COLLECT_PENDING $Name dispatch=$id 还没有 worker_done" + $(if ($other.Count) { "；收到 $($other -join ', ')（escalation 按 references/orca.md 处理）" } else { '' })
            exit 1
        }
        $payload = Get-MessagePayload $done
        $outcome = [string]$payload.outcome
        $notes = [System.Collections.Generic.List[string]]::new()
        $report = ''
        $verdictConflict = $false
        $transcriptPath = Join-Path $dir "logs\$Name.transcript.md"
        $workerDonePath = Join-Path $dir "logs\$Name.worker_done.md"
        $reportPath = Join-Path $dir "logs\$Name.md"
        $ok = $true
        if ($rnr -eq 'codex') {
            # codex 的 worker_done 只是摘要，完整报告是 transcript 里最后一段 assistant 文本
            $msgs = @(Read-OrcaTranscriptMessages $id)
            $startUtc = ConvertTo-UtcDateTime $(if ($info.Contains('started')) { $info['started'] } else { $null })
            $afterMsgs = @(
                foreach ($m in $msgs) {
                    if ($m.role -ne 'assistant') { continue }
                    $mTs = if ($m -is [System.Collections.IDictionary] -and $m.Contains('timestamp')) { $m['timestamp'] } else { $m.timestamp }
                    $mUtc = ConvertTo-UtcDateTime $mTs
                    if ($null -eq $startUtc -or $null -eq $mUtc -or $mUtc -lt $startUtc) { continue }
                    [pscustomobject]@{ Utc = $mUtc; Msg = $m }
                }
            ) | Sort-Object { $_.Utc.Ticks }
            $texts = foreach ($entry in $afterMsgs) {
                foreach ($b in @($entry.Msg.blocks)) { if ($b.type -eq 'text' -and $b.text) { $b.text } }
            }
            $transcriptText = [string](@($texts) | Select-Object -Last 1)
            # 续接的会话里 codex 常把完整报告写进 worker_done，交付后再补一句短话；
            # 收集时这句短话可能还没写完（B3-F2 只存下了「B3-F2」）。开发角色照旧两者取长；
            # 审查角色还要防 Orca 截断和双边结论冲突。
            $body = [string]$done.body
            if ($role -ne 'review') {
                $report = Select-LongerCodexReport $transcriptText $body $notes
            } elseif (Test-TranscriptTextTruncated $transcriptText) {
                $report = $body
                $notes.Add('NOTE transcript 最后一段被 Orca 截断，改用 worker_done 正文（完整报告见 codex 会话日志 ~\.codex\sessions\<年>\<月>\<日>\rollout-*.jsonl 的 task_complete.last_agent_message）')
            } else {
                $tVerdict = Get-ReviewVerdict $transcriptText
                $bVerdict = Get-ReviewVerdict $body
                if ($tVerdict -and $bVerdict -and ($tVerdict -ne $bVerdict)) {
                    $verdictConflict = $true
                    $ok = $false
                    $notes.Add("REVIEW_VERDICT_CONFLICT transcript=$tVerdict worker_done=$bVerdict（两份原文已分别存于 $transcriptPath 与 $workerDonePath；恢复见 references/orca.md）")
                    foreach ($pair in @(
                        @($transcriptPath, $transcriptText),
                        @($workerDonePath, $body)
                    )) {
                        try {
                            Set-Content -LiteralPath $pair[0] -Value $pair[1] -Encoding utf8NoBOM -ErrorAction Stop
                        } catch {
                            $notes.Add("ERROR 写入冲突原文 $($pair[0]) 失败：$($_.Exception.Message)")
                        }
                    }
                    if (Test-Path -LiteralPath $reportPath -PathType Leaf) {
                        try {
                            Remove-Item -LiteralPath $reportPath -Force -ErrorAction Stop
                        } catch {
                            $notes.Add("ERROR 删除旧报告 $reportPath 失败：$($_.Exception.Message)")
                        }
                    }
                } elseif ($tVerdict -and -not $bVerdict) {
                    $report = $transcriptText
                    if ($body.Length -gt $transcriptText.Length) {
                        $notes.Add('NOTE worker_done 正文没有结论，存的是 transcript 最后一段')
                    }
                } elseif ($bVerdict -and -not $tVerdict) {
                    $report = $body
                    if (-not $transcriptText) {
                        $notes.Add('NOTE transcript 里没有正文，存的是 worker_done 的正文')
                    } elseif ($body.Length -gt $transcriptText.Length) {
                        $notes.Add('NOTE worker_done 正文比 transcript 最后一段长，存的是 worker_done 的正文')
                    } else {
                        $notes.Add('NOTE transcript 最后一段没有结论，存的是 worker_done 的正文')
                    }
                } else {
                    $report = Select-LongerCodexReport $transcriptText $body $notes
                }
            }
        } else {
            $report = "Subject: $($done.subject)`n`n$($done.body)"
        }
        if (-not $verdictConflict) {
            Set-Content -LiteralPath $reportPath -Value $report -Encoding utf8NoBOM
        }
        if ($role -eq 'review') {
            if ($outcome -cne 'succeeded') {
                $ok = $false
                $notes.Add("WORKER_OUTCOME $(if ($outcome) { $outcome } else { 'missing' })（看报告）")
            }
        } elseif ($outcome -and $outcome -ne 'succeeded') {
            $ok = $false
            $notes.Add("WORKER_OUTCOME $outcome（看报告）")
        }
        $verdict = ''
        if ($role -eq 'review') {
            if (-not $verdictConflict) {
                $verdict = Get-ReviewVerdict $report
                if (-not $verdict) {
                    $ok = $false
                    $notes.Add('REVIEW_VERDICT_MISSING 报告最后一行不是 PASS 或 NEEDS_CHANGES')
                    $notes.Add('处理：取完整报告见 references/orca.md 的「dispatch 和 collect」（agy 从终端翻）和「卡流程外的 worker」的「取报告」（codex 会话日志）')
                }
            }
        } else {
            $gitRoot = Get-ReportGitRoot $(if ($rnr -eq 'codex') { $report } else { [string]$done.body })
            $oldWt = [string]$info.old_worktree
            if ($gitRoot) {
                if (-not (Test-SameGitRoot $gitRoot $wt)) {
                    $ok = $false
                    $notes.Add("WRONG_GIT_ROOT 报告是 $gitRoot，本卡工作树是 $wt")
                }
            } elseif ($info.resumed_from -and $info.resumed_from -ne $Task) {
                $notes.Add('NOTE 跨卡续接的开发报告开头没有 Git 根目录')
            }
            if ($oldWt -and (Test-Path -LiteralPath $oldWt -PathType Container)) {
                try { $oldRoot = Invoke-Git @('-C', $oldWt, 'rev-parse', '--show-toplevel') }
                catch { $oldRoot = '' }
                if (Test-SameGitRoot $oldRoot $oldWt) {
                    $oldChanges = @(Invoke-Git @('-C', $oldWt, 'status', '--porcelain'))
                    if ($oldChanges.Count) {
                        $ok = $false
                        $notes.Add("OLD_WORKTREE_CHANGED $oldWt（$($oldChanges.Count) 项改动）")
                    }
                } else {
                    $notes.Add("NOTE 无法确认旧工作树 $oldWt 为 Git 工作树根目录")
                }
            }
        }
        $endedAt = $null
        if ($done -is [System.Collections.IDictionary] -and $done.Contains('created_at') -and $null -ne $done.created_at) {
            if ($done.created_at -is [datetime]) {
                $endedAt = $done.created_at.ToUniversalTime()
            } else {
                try { $endedAt = ([datetime]$done.created_at).ToUniversalTime() }
                catch {
                    $rawEnd = ([string]$done.created_at).Trim()
                    if ($rawEnd) { $endedAt = $rawEnd }
                }
            }
        }
        $secondsVal = $null
        $secs = ''
        try {
            $secondsVal = [long](([datetime]$done.created_at).ToUniversalTime() - ([datetime]$info.started).ToUniversalTime()).TotalSeconds
            $secs = " ${secondsVal}s"
        } catch { }
        $r = Invoke-Check -Label $Name -Mode $(if ($role -eq 'review') { 'readonly' } else { 'scope' })
        $collectOk = ($ok -and $r.Ok)
        Update-State -Mutate {
            param($latestState)
            $latestInfo = if (
                $latestState.Contains('orca') -and $latestState.orca -is [System.Collections.IDictionary] -and
                $latestState.orca.Contains('runs') -and $latestState.orca.runs -is [System.Collections.IDictionary] -and
                $latestState.orca.runs.Contains($Name) -and $latestState.orca.runs[$Name] -is [System.Collections.IDictionary]
            ) {
                $latestState.orca.runs[$Name]
            } else {
                $null
            }
            if (-not $latestInfo) { throw "state.json 里没有 $Name 的 Orca dispatch：先 dispatch" }
            if ($null -ne $endedAt) { $latestInfo.ended = $endedAt } elseif ($latestInfo.Contains('ended')) { $null = $latestInfo.Remove('ended') }
            if ($null -ne $secondsVal) { $latestInfo.seconds = $secondsVal } elseif ($latestInfo.Contains('seconds')) { $null = $latestInfo.Remove('seconds') }
            $latestInfo.outcome = $outcome
            if ($role -eq 'review' -and $verdict) { $latestInfo.verdict = $verdict } elseif ($latestInfo.Contains('verdict')) { $null = $latestInfo.Remove('verdict') }
            $latestInfo.check = $r.Summary
            $latestInfo.collected_ok = $collectOk
            if ($latestInfo.Contains('accepted_at')) { $null = $latestInfo.Remove('accepted_at') }
            if ($latestInfo.Contains('accepted_items')) { $null = $latestInfo.Remove('accepted_items') }
        }
        "$(if ($collectOk) { 'COLLECT_OK' } else { 'COLLECT_FAILED' }) $Name $rnr dispatch=$id outcome=$outcome$secs" + $(if ($verdict) { " review=$verdict" } else { '' })
        if ($verdictConflict) {
            "  transcript: $transcriptPath"
            "  worker_done: $workerDonePath"
        } else {
            "  output: $reportPath"
        }
        $notes
        $r.Lines
        if (-not $collectOk) { exit 1 }
    }
    'check' {
        Need $Name '-Name'
        $r = Invoke-Check -Label $Name -Mode $(if ($ReadOnly) { 'readonly' } else { 'scope' })
        $r.Lines
        if (-not $r.Ok) { exit 1 }
    }
    'accept' {
        Need $Name '-Name'
        Need $Items '-Items'
        $s = Read-State
        if (-not (Test-Path -LiteralPath $wt -PathType Container)) {
            "ACCEPT_REFUSED 找不到工作树 $wt"
            exit 1
        }
        $wtHead = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD'))[0]
        if ($wtHead -cne ([string]$s.head)) {
            "ACCEPT_REFUSED HEAD $wtHead 不在最后快照 $($s.head) 上"
            exit 1
        }
        $headTree = Get-CommitTree $wt 'HEAD'
        $elig = Test-LatestReviewEligible $s $wt $headTree $Name
        if (-not $elig.Ok) {
            "ACCEPT_REFUSED $($elig.Reason)"
            exit 1
        }
        if ($elig.Verdict -cne 'NEEDS_CHANGES') {
            "ACCEPT_REFUSED 审查 $Name 结论为 $($elig.Verdict)（需要 NEEDS_CHANGES）"
            exit 1
        }
        $triage = Resolve-TaskTriageFile $Items $origCwd $dir
        if (-not $triage.Ok) {
            "ACCEPT_REFUSED $($triage.Reason)"
            if (-not (Test-Path -LiteralPath $triage.FullPath -PathType Leaf)) {
                "处理：相对路径从当前目录算，应写成 tasks\$Task\<文件>"
            }
            exit 1
        }
        $acceptedAt = (Get-Date).ToUniversalTime().ToString('o')
        $acceptRefusedReason = ''
        Update-State -Mutate {
            param($latestState)
            if ($wtHead -cne ([string]$latestState.head)) {
                $script:acceptRefusedReason = "HEAD $wtHead 不在最后快照 $($latestState.head) 上"
                return
            }
            $latestElig = Test-LatestReviewEligible $latestState $wt $headTree $Name
            if (-not $latestElig.Ok) {
                $script:acceptRefusedReason = $latestElig.Reason
                return
            }
            if ($latestElig.Verdict -cne 'NEEDS_CHANGES') {
                $script:acceptRefusedReason = "审查 $Name 结论为 $($latestElig.Verdict)（需要 NEEDS_CHANGES）"
                return
            }
            if (-not (Test-Path -LiteralPath $triage.FullPath -PathType Leaf)) {
                $script:acceptRefusedReason = "分诊文件不存在：$($triage.FullPath)"
                return
            }
            $targetEntry = if ($latestElig.Review.Source -eq 'orca') {
                $latestState.orca.runs[$Name]
            } else {
                $latestState.runs[$Name]
            }
            $targetEntry.accepted_at = $acceptedAt
            $targetEntry.accepted_items = $triage.RelPath
        }
        if ($acceptRefusedReason) {
            "ACCEPT_REFUSED $acceptRefusedReason"
            exit 1
        }
        "ACCEPTED $Name"
    }
    'test' {
        Need $Name '-Name'
        $s = Read-State
        $log = Join-Path $dir "logs\$Name.log"
        if (Test-Path -LiteralPath $log) { throw "$log 已经存在：换一个 -Name" }
        if ($testCommand -isnot [string] -or -not $testCommand.Trim()) {
            throw "$crewFile 的 test_command 必须是非空字符串"
        }
        Assert-ReadyToRun $s
        $preHead = [string]$s.head
        $preTree = Get-CommitTree $wt $preHead
        $cmdHash = Get-TestCommandHash $testCommand $py
        $selfProc = [System.Diagnostics.Process]::GetProcessById($PID)
        try { $procStarted = $selfProc.StartTime.ToUniversalTime().ToString('o') }
        finally { $selfProc.Dispose() }
        $startedAt = (Get-Date).ToUniversalTime().ToString('o')
        $runningEntry = [ordered]@{
            passed       = $false
            result       = 'running'
            commit       = $preHead
            tree         = $preTree
            command_hash = $cmdHash
            pid          = $PID
            pid_started  = $procStarted
            started      = $startedAt
            clean_before = $true
        }
        Update-State -Mutate {
            param($latestState)
            if (-not $latestState.Contains('tests') -or $latestState.tests -isnot [System.Collections.IDictionary]) {
                $latestState.tests = [ordered]@{}
            }
            $latestState.tests[$Name] = $runningEntry
        }
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        if (-not ('OilCrew.TrackedProcess' -as [type])) {
            $tpSource = Join-Path $PSScriptRoot 'TrackedProcess.cs'
            Add-Type -TypeDefinition (Get-Content -LiteralPath $tpSource -Raw -Encoding utf8)
        }

        $expanded = Expand-TestTokens $testCommand $py
        $wrapper = "`$ErrorActionPreference = 'Continue'; `$PSNativeCommandUseErrorActionPreference = `$false; `$LASTEXITCODE = 0`n$expanded`n`$ok = `$?; if (`$LASTEXITCODE -and `$LASTEXITCODE -ne 0) { exit `$LASTEXITCODE }; if (-not `$ok) { exit 1 }; exit 0"
        $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($wrapper))
        $pwshExe = (Get-Process -Id $PID).Path
        $outerWrapper = "`$ErrorActionPreference = 'Stop'; `$PSNativeCommandUseErrorActionPreference = `$false`n`$logPath = $(Quote-PsSingle $log)`n& $(Quote-PsSingle $pwshExe) -NoProfile -EncodedCommand '$enc' *> `$logPath`nexit `$LASTEXITCODE"
        $outerEnc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($outerWrapper))
        $timedOut = $false
        $code = 1
        $tracked = [OilCrew.TrackedProcess]::Start($pwshExe, [string[]]@('-NoProfile', '-EncodedCommand', $outerEnc), $wt, $false)
        try {
            if ($tracked.Wait($testTimeoutSeconds * 1000)) {
                $code = $tracked.GetExitCode()
            } else {
                $timedOut = $true
                $tracked.KillTree(124)
                $code = 124
            }
        } finally {
            $tracked.Dispose()
        }
        $secs = [int]$sw.Elapsed.TotalSeconds
        if ($timedOut) {
            $line = "TEST_TIMEOUT wall=${secs}s（日志 $log）"
        } else {
            $text = if (Test-Path -LiteralPath $log) { @(Get-Content -LiteralPath $log -Encoding utf8) } else { @() }
            # 若测试输出包含 SUITE 汇总行，则沿用既有格式汇总和各套件耗时；通过与否只按退出码判断
            $suites = @($text | Select-String -Pattern '^SUITE (\S+) ran=(\d+) failed=(\d+) skipped=(\d+) seconds=([\d.]+) (OK|FAILED)$')
            if ($suites.Count) {
                $total = 0; $failed = 0; $skipped = 0
                $per = foreach ($m in $suites) {
                    $g = $m.Matches[0].Groups
                    $total += [int]$g[2].Value; $failed += [int]$g[3].Value; $skipped += [int]$g[4].Value
                    "$($g[1].Value) $($g[2].Value) $($g[5].Value)s" + $(if ($g[6].Value -ne 'OK') { ' FAILED' } else { '' })
                }
                $summary = "$($total - $failed)/$total skipped=$skipped wall=${secs}s | $($per -join ' | ')"
                $line = if ($code -eq 0) { "TEST_OK $summary" } else { "TEST_FAILED $summary（日志 $log）" }
            } else {
                $line = if ($code -eq 0) { "TEST_OK exit=0 wall=${secs}s" } else { "TEST_FAILED exit=$code wall=${secs}s（日志 $log）" }
            }
        }
        $postHead = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD'))[0]
        $dirtyFiles = @(Get-DirtyWorktreeFiles $wt)
        if ($postHead -cne $preHead) {
            $dirtyFiles += "HEAD:$($preHead.Substring(0, [Math]::Min(7, $preHead.Length)))->$($postHead.Substring(0, [Math]::Min(7, $postHead.Length)))"
        }
        $cleanAfter = ($postHead -ceq $preHead) -and ($dirtyFiles.Count -eq 0)
        $resultVal = if ($timedOut) { 'timeout' } elseif ($code -eq 0) { 'passed' } else { 'failed' }
        $testEntry = [ordered]@{
            passed       = (-not $timedOut -and $code -eq 0)
            result       = $resultVal
            summary      = $line
            seconds      = $secs
            commit       = $preHead
            tree         = $preTree
            command_hash = $cmdHash
            pid          = $PID
            pid_started  = $procStarted
            started      = $startedAt
            ended        = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
            clean_before = $true
            clean        = $cleanAfter
            dirty_files  = [string[]]@($dirtyFiles)
        }
        Update-State -Mutate {
            param($latestState)
            if (-not $latestState.Contains('tests') -or $latestState.tests -isnot [System.Collections.IDictionary]) {
                $latestState.tests = [ordered]@{}
            }
            $latestState.tests[$Name] = $testEntry
        }
        $line
        if (-not $cleanAfter) {
            "NOTE 测试过程中工作树有变化（不计入门禁）：$($dirtyFiles -join ', ')"
        }
        if ($timedOut -or $code -ne 0) { exit 1 }
    }
    'snapshot' {
        Need $Name '-Name'
        $s = Read-State
        if (@($s.snapshots | Where-Object { $_.name -eq $Name }).Count) { throw "快照名 $Name 已经用过" }
        $r = Invoke-Check -Label "$Name-snapshot" -Mode $(if ($Force) { 'refs' } else { 'scope' })
        $r.Lines
        if (-not $r.Ok) { exit 1 }
        if (-not @(Invoke-Git @('-C', $wt, 'status', '--porcelain')).Count) { throw '没有改动可以提交' }
        Invoke-Git @('-C', $wt, 'add', '-A') | Out-Null
        Invoke-Git @('-C', $wt, 'commit', '-q', '-m', "wip(${Task}): $Name") | Out-Null
        $sha = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD'))[0]
        $snap = [ordered]@{ name = $Name; sha = $sha }
        if ($r.Renamed.Count) { $snap.renamed = [string[]]@($r.Renamed) }
        Update-State -WriteFailedContext "snapshot $sha" -Mutate {
            param($latestState)
            $existingSnaps = @()
            if ($latestState.Contains('snapshots') -and $null -ne $latestState.snapshots) {
                $existingSnaps = @($latestState.snapshots)
            }
            if (@($existingSnaps | Where-Object { $_.name -eq $Name }).Count) { throw "快照名 $Name 已经用过" }
            $latestState.head = $sha
            $latestState.snapshots = @($existingSnaps) + @($snap)
        }
        "SNAPSHOT $Name $($sha.Substring(0, 7))"
    }
    'squash' {
        Need $MessageFile '-MessageFile'
        $msgPath = Resolve-Abs $MessageFile $origCwd
        if (-not (Test-Path -LiteralPath $msgPath)) { throw "没有提交信息文件 $msgPath" }
        $msgRaw = [string](Get-Content -LiteralPath $msgPath -Raw -Encoding utf8)
        if ([string]::IsNullOrWhiteSpace($msgRaw)) { throw "提交说明 $msgPath 不能为空" }
        $msgLines = @($msgRaw.Trim("`r", "`n") -split '\r?\n')
        if ($msgLines.Count -ge 2 -and $msgLines[1].Trim() -ne '') {
            throw "提交说明 $msgPath 有多行时第二行必须是空行（避免标题和正文连在一起）"
        }
        $s = Read-State
        $r = Invoke-Check -Label 'squash' -Mode 'readonly'
        $r.Lines
        if (-not $r.Ok) { exit 1 }
        $target = if ($Onto) { @(Invoke-Git @('-C', $wt, 'rev-parse', $Onto))[0] } else { $s.base }
        try { Invoke-Git @('-C', $wt, 'merge-base', '--is-ancestor', $target, 'HEAD') | Out-Null }
        catch { throw "$target 不是 HEAD 的祖先" }
        $tree = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD^{tree}'))[0]
        $currentCmdHash = Get-TestCommandHash $testCommand $py
        $gate = Get-MergeGateStatus $s $wt $tree $currentCmdHash
        if (-not $gate.Allowed) {
            "GATE_REFUSED $($gate.Reason)"
            exit 1
        }
        $gate.GateOkLine
        $wip = "$branch-wip"
        Invoke-Git @('-C', $wt, 'branch', $wip, 'HEAD') | Out-Null
        Invoke-Git @('-C', $wt, 'reset', '-q', '--soft', $target) | Out-Null
        Invoke-Git @('-C', $wt, 'commit', '-q', '-F', $msgPath) | Out-Null
        $sha = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD'))[0]
        $newTree = @(Invoke-Git @('-C', $wt, 'rev-parse', 'HEAD^{tree}'))[0]
        if ($newTree -ne $tree) { throw "压缩后的树 $newTree 和压缩前的 $tree 不一样；原来的提交链在 $wip" }
        Update-State -WriteFailedContext "squash $sha" -Mutate {
            param($latestState)
            $latestState.head = $sha
            $latestState.squashed = $sha
        }
        $qRepo = Quote-PsSingle $Repo
        $qWt = Quote-PsSingle $wt
        $qMain = Quote-PsSingle $mainBranch
        $qBranch = Quote-PsSingle $branch
        $repoHead = @(Invoke-Git @('-C', $Repo, 'rev-parse', '--abbrev-ref', 'HEAD'))[0]
        "SQUASHED $($sha.Substring(0, 7)) tree=$($tree.Substring(0, 7)) backup=$wip"
        if ($repoHead -ne $mainBranch) {
            "提示（仓库当前检出的是 $repoHead，不是主分支 $mainBranch，请先切到主分支再合并）：git -C $qRepo checkout $qMain"
        }
        "合并到主分支 $mainBranch（用户批准后）：git -C $qRepo merge --ff-only $sha"
        "清理：git -C $qRepo worktree remove $qWt; git -C $qRepo branch -d $qBranch"
    }
    'status' {
        $multiTask = ($taskIds.Count -gt 1)
        $currentCmdHash = Get-TestCommandHash $testCommand $py
        $masterSha = ''
        try { $masterSha = @(Invoke-Git @('-C', $Repo, 'rev-parse', "refs/heads/$mainBranch"))[0] } catch { }
        $allRoundRows = [System.Collections.Generic.List[string]]::new()
        $allExtraRuns = [System.Collections.Generic.List[object]]::new()
        $latestOrca = $null
        $latestOrcaTicks = [long]-2
        $latestOrcaSeq = -1
        $orcaSeq = 0

        foreach ($oneTask in $taskIds) {
            $tWt = Join-Path $Root "wt\$oneTask"
            $tDir = Join-Path $Root "tasks\$oneTask"
            $tStateFile = Join-Path $tDir 'state.json'
            if ($multiTask -and -not (Test-Path -LiteralPath $tStateFile -PathType Leaf)) {
                "STATUS $oneTask 未开工"
                continue
            }
            $s = Read-StateFrom $tStateFile
            $taskId = Get-DictField $s 'task' $oneTask
            $baseFull = Get-DictField $s 'base' ''
            $baseShort = Format-ShortSha $baseFull
            $headShort = Format-ShortSha $(Get-DictField $s 'head' '')
            $squashedFull = Get-DictField $s 'squashed' ''
            $squashedShort = Format-ShortSha $squashedFull
            $masterState = '-'
            $isMerged = $false
            if ($masterSha) {
                if ($squashedFull) {
                    try { Invoke-Git @('-C', $Repo, 'merge-base', '--is-ancestor', $squashedFull, $masterSha) | Out-Null; $isMerged = $true }
                    catch { }
                }
                if ($isMerged) {
                    $masterState = "已合并($(Format-ShortSha $masterSha))"
                } elseif ($baseFull) {
                    $masterState = if ($masterSha -eq $baseFull) { '未动' } else { "已动($(Format-ShortSha $masterSha))" }
                }
            }
            $wtExists = Test-Path -LiteralPath $tWt -PathType Container
            $wtState = if ($wtExists) { '在' } else { '不在' }
            $dirtyState = '-'
            $dirtyCountNum = 0
            $currentHead = ''
            if ($wtExists) {
                try { $currentHead = @(Invoke-Git @('-C', $tWt, 'rev-parse', 'HEAD'))[0] } catch { }
                try {
                    $dirtyCountNum = @(Invoke-Git @('-C', $tWt, 'status', '--porcelain', '--untracked-files=all')).Count
                    $dirtyState = [string]$dirtyCountNum
                } catch { }
            }
            $treeLookupRepo = if ($wtExists) { $tWt } else { $Repo }
            $currentHeadTree = if ($wtExists) { Get-CommitTree $tWt 'HEAD' } else { Get-CommitTree $Repo ([string](Get-DictField $s 'head' '')) }
            "STATUS $taskId base=$baseShort head=$headShort squashed=$squashedShort ${mainBranch}=$masterState 工作树=$wtState 未提交=$dirtyState"

            $allRuns = @(Get-AllRunEntries $s)
            $testsDict = if ($s.Contains('tests') -and $s.tests -is [System.Collections.IDictionary]) { $s.tests } else { $null }

            $roundMap = @{}
            $ensureRound = {
                param([int]$Num, [string]$Key)
                if (-not $roundMap.ContainsKey($Num)) {
                    $roundMap[$Num] = [pscustomobject]@{
                        Key   = $Key
                        Devs  = [System.Collections.Generic.List[object]]::new()
                        Revs  = [System.Collections.Generic.List[object]]::new()
                        Tests = [System.Collections.Generic.List[object]]::new()
                    }
                }
                $roundMap[$Num]
            }
            $uncollectedLines = [System.Collections.Generic.List[string]]::new()

            if ($allRuns.Count -gt 0) {
                foreach ($item in $allRuns) {
                    $runName = $item.Name
                    $run = $item.Run
                    $rnrVal = Get-DictField $run 'runner'
                    $roleVal = Get-DictField $run 'role'
                    $modelVal = Get-DictField $run 'model'
                    $effortVal = Get-DictField $run 'effort'
                    $dispVal = Get-DictField $run 'dispatch'
                    $secRaw = Get-DictField $run 'seconds' ''
                    $secVal = if ($secRaw -ne '') { "${secRaw}s" } else { '-' }
                    $outVal = Get-DictField $run 'outcome'
                    $verdVal = Get-DictField $run 'verdict'
                    $chkVal = Get-DictField $run 'check'
                    $stateCollected = ((Get-DictField $run 'ended' '') -ne '') -or ((Get-DictField $run 'check' '') -ne '') -or ((Get-DictField $run 'outcome' '') -ne '')
                    if ($item.Source -eq 'run') {
                        $collected = $stateCollected
                        if (-not $multiTask) {
                            $headRunShort = Format-ShortSha $(Get-DictField $run 'head' '')
                            $collOkTag = if ($run.Contains('collected_ok') -and $run['collected_ok'] -eq $true) { 'true' } elseif ($run.Contains('collected_ok')) { 'false' } else { '-' }
                            $pendingTag = if (-not $collected) { ' 未 collect' } else { '' }
                            "RUN $runName runner=$rnrVal role=$roleVal source=run head=$headRunShort seconds=$secVal verdict=$verdVal check=$chkVal collected_ok=$collOkTag$pendingTag"
                        } elseif (-not $collected) {
                            $startedVal = Format-Timestamp $(if ($run.Contains('started')) { $run['started'] } else { $null })
                            $uncollectedLines.Add("未结束 $runName source=run started=$startedVal（不经 Orca：不用 collect，等命令自己结束）")
                        }
                    } else {
                        $logExists = Test-Path -LiteralPath (Join-Path $tDir "logs\$runName.md") -PathType Leaf
                        $logVal = if ($logExists) { '在' } else { '不在' }
                        $collected = if ($multiTask) { $stateCollected } else { $logExists -or $stateCollected }
                        if (-not $multiTask) {
                            $pendingTag = if (-not $collected) { ' 未 collect' } else { '' }
                            "RUN $runName runner=$rnrVal role=$roleVal model=$modelVal effort=$effortVal dispatch=$dispVal seconds=$secVal outcome=$outVal verdict=$verdVal check=$chkVal logs\$runName.md=$logVal$pendingTag"
                        } else {
                            if (-not $collected) {
                                $orcaRunVal = Get-DictField $run 'run'
                                $startedVal = Format-Timestamp $(if ($run.Contains('started')) { $run['started'] } else { $null })
                                $savedNote = if ($logExists) { "（报告已存 logs\$runName.md，状态未写：用同一个名字重跑 collect -Name $runName）" } else { '' }
                                $uncollectedLines.Add("未收集 $runName dispatch=$dispVal run=$orcaRunVal started=$startedVal$savedNote")
                            }
                            $runIdVal = Get-DictField $run 'run' ''
                            if ($runIdVal) {
                                $stDt = ConvertTo-UtcDateTime $(if ($run.Contains('started')) { $run['started'] } else { $null })
                                $ticks = if ($null -ne $stDt) { $stDt.Ticks } else { [long]-1 }
                                if ($ticks -gt $latestOrcaTicks -or ($ticks -eq $latestOrcaTicks -and $orcaSeq -gt $latestOrcaSeq)) {
                                    $latestOrca = [pscustomobject]@{ Task = $taskId; Name = $runName; RunId = $runIdVal }
                                    $latestOrcaTicks = $ticks
                                    $latestOrcaSeq = $orcaSeq
                                }
                                $orcaSeq++
                            }
                        }
                    }

                    $entry = [pscustomobject]@{ Task = $taskId; Name = $runName; Run = $run; Collected = $collected }
                    $rp = Get-RoundPrefix $runName
                    if ($null -ne $rp) {
                        $rb = & $ensureRound $rp.Num $rp.Key
                        $draftRole = if ($roleVal -eq 'dev' -or $roleVal -eq 'review') {
                            $roleVal
                        } elseif ($runName -match '(?:^|[-_.])(?:rereview|review)(?:$|[-_.\d])') {
                            'review'
                        } elseif ($runName -match '(?:^|[-_.])(?:dev|fix)(?:$|[-_.\d])') {
                            'dev'
                        } elseif ($rnrVal -eq 'codex') {
                            'review'
                        } else {
                            'dev'
                        }
                        if ($draftRole -eq 'review') { $rb.Revs.Add($entry) } else { $rb.Devs.Add($entry) }
                    } else {
                        $allExtraRuns.Add($entry)
                    }
                }
            } elseif (-not $multiTask -and $s.Contains('sessions') -and $s.sessions -is [System.Collections.IDictionary]) {
                if ($s.sessions.Count -gt 0) {
                    $pairs = @(foreach ($k in $s.sessions.Keys) { "$k=$(Get-DictField $s.sessions $k)" })
                    "SESSIONS $($pairs -join ' ')"
                } else {
                    'SESSIONS -'
                }
            }

            $testStatusMap = @{}
            if ($null -ne $testsDict -and $testsDict.Count -gt 0) {
                foreach ($tName in $testsDict.Keys) {
                    $t = $testsDict[$tName]
                    $tStatus = Get-TestEntryStatus $t $currentHeadTree $currentCmdHash
                    $testStatusMap[$tName] = $tStatus
                    if (-not $multiTask) {
                        $passedVal = if ($t -is [System.Collections.IDictionary] -and $t.Contains('passed') -and $null -ne $t['passed']) {
                            if ([bool]$t['passed']) { 'true' } else { 'false' }
                        } else {
                            '-'
                        }
                        $secRaw = Get-DictField $t 'seconds' ''
                        $secVal = if ($secRaw -ne '') { "${secRaw}s" } else { '-' }
                        $endedVal = Format-Timestamp $(if ($t -is [System.Collections.IDictionary] -and $t.Contains('ended')) { $t['ended'] } else { $null })
                        $sumVal = Get-DictField $t 'summary'
                        $cleanNote = if ($t -is [System.Collections.IDictionary] -and $t.Contains('clean') -and $t['clean'] -eq $false) {
                            $df = if ($t.Contains('dirty_files') -and $null -ne $t['dirty_files']) { @($t['dirty_files']) -join ',' } else { '' }
                            if ($df) { " clean=false($df)" } else { ' clean=false' }
                        } else { '' }
                        "TEST $tName passed=$passedVal seconds=$secVal ended=$endedVal state=$($tStatus.State)$cleanNote | $sumVal"
                    }
                    $rp = Get-RoundPrefix $tName
                    if ($null -ne $rp) {
                        $rb = & $ensureRound $rp.Num $rp.Key
                        $rb.Tests.Add([pscustomobject]@{ Name = $tName; Test = $t })
                    }
                }
            }

            if (-not $multiTask -or -not $isMerged) {
                $hashPrefix = if ($currentCmdHash) { $currentCmdHash.Substring(0, 12) } else { '-' }
                $gateCheck = Get-MergeGateStatus $s $treeLookupRepo $currentHeadTree $currentCmdHash $tDir
                if ($wtExists -and $currentHead -and $currentHead -cne ([string](Get-DictField $s 'head' ''))) {
                    "门禁：不可合并（HEAD $currentHead 不在最后快照 $(Get-DictField $s 'head' '') 上） | 命令哈希=$hashPrefix"
                } elseif ($wtExists -and $dirtyCountNum -gt 0) {
                    "门禁：不可合并（工作树有 $dirtyCountNum 项未提交改动） | 命令哈希=$hashPrefix"
                } elseif ($gateCheck.Allowed) {
                    "门禁：可合并（$($gateCheck.StatusBasis)） | 命令哈希=$hashPrefix"
                } else {
                    "门禁：不可合并（$($gateCheck.Reason)） | 命令哈希=$hashPrefix"
                }
                if ($multiTask) {
                    foreach ($ul in $uncollectedLines) { $ul }
                }
            }

            $snaps = if ($s.Contains('snapshots') -and $null -ne $s.snapshots) { @($s.snapshots) } else { @() }
            foreach ($snap in $snaps) {
                $snapName = Get-DictField $snap 'name' ''
                if ($snapName -cmatch '^r([0-9]+)$') {
                    $null = & $ensureRound ([int]$Matches[1]) $snapName
                }
            }

            foreach ($num in @($roundMap.Keys | Sort-Object)) {
                $rb = $roundMap[$num]
                $rk = $rb.Key
                $matchSnap = @($snaps | Where-Object { (Get-DictField $_ 'name' '') -eq $rk }) | Select-Object -Last 1
                $snapShort = Format-ShortSha $(Get-DictField $matchSnap 'sha' '')
                $snapCell = if ($snapShort -ne '-') { "``$snapShort``" } else { '-' }
                $devCell = if ($rb.Devs.Count -gt 0) {
                    (@($rb.Devs | ForEach-Object { Format-DraftRunCell $_.Run $false $_.Collected })) -join '；'
                } else { '-' }
                $chkParts = @($rb.Devs | ForEach-Object { Get-DictField $_.Run 'check' '' } | Where-Object { $_ -ne '' })
                $chkPart = if ($chkParts.Count -gt 0) { $chkParts -join '；' } else { '' }
                $testPart = if ($rb.Tests.Count -gt 0) {
                    (@($rb.Tests | ForEach-Object {
                        $rl = if ($testStatusMap.ContainsKey($_.Name)) { $testStatusMap[$_.Name].State } else { '' }
                        $txt = Format-DraftTestCell $_.Test $rl
                        if ($rb.Tests.Count -gt 1 -and $_.Name -ne $rk) { "$($_.Name) $txt" } else { $txt }
                    })) -join '；'
                } else { '' }
                $checkTestCell = if ($chkPart -and $testPart) { "$chkPart；$testPart" }
                                 elseif ($chkPart) { "$chkPart；-" }
                                 elseif ($testPart) { "-；$testPart" }
                                 else { '-' }
                $revCell = if ($rb.Revs.Count -gt 0) {
                    (@($rb.Revs | ForEach-Object { Format-DraftRunCell $_.Run $true $_.Collected })) -join '；'
                } else { '-' }
                $allRoundRows.Add("| $taskId | $rk | $snapCell | $devCell | $checkTestCell | $revCell |")
            }
        }

        if ($allRoundRows.Count -gt 0 -or $allExtraRuns.Count -gt 0) {
            '各轮记录：'
            if ($allRoundRows.Count -gt 0) {
                '| 卡 | 轮次 | 快照 | 开发（模型，运行号，秒） | 检查和测试 | 审查（模型，运行号，秒）和结论 |'
                '|---|---|---|---|---|---|'
                foreach ($row in $allRoundRows) { $row }
            }
            if ($allExtraRuns.Count -gt 0) {
                '非 r<N> 派发：'
                foreach ($er in $allExtraRuns) {
                    $rObj = $er.Run
                    $rRole = Get-DictField $rObj 'role'
                    $isRev = ($rRole -eq 'review')
                    $cellText = Format-DraftRunCell $rObj $isRev $er.Collected
                    $chkText = Get-DictField $rObj 'check'
                    $hasRevCheckFail = $isRev -and $chkText -and $chkText -ne '-' -and $chkText -ne 'CHECK_OK'
                    $chkSuffix = if ($hasRevCheckFail) { '' } else { "；check=$chkText" }
                    $cardPrefix = if ($multiTask) { "$($er.Task) " } else { '' }
                    "- $cardPrefix$($er.Name)（$rRole）：$cellText$chkSuffix"
                }
            }
        }
        if ($multiTask) {
            if ($null -ne $latestOrca) {
                "最近 Orca run：$($latestOrca.RunId)（$($latestOrca.Task) $($latestOrca.Name)）"
            } else {
                '最近 Orca run：-'
            }
        }
    }
    }
} catch {
    "ERROR $($_.Exception.Message)"
    exit 2
}
exit 0
