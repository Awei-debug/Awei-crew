# 本仓库自身的开发测试入口，不是给其他项目用的通用工具；回归验收是同目录的 oil-test-accept.ps1。
# 用法：pwsh -NoProfile -File <仓库或工作树根目录>\tools\oil-test.ps1 [-Source <工作树路径>] [-Skill oil-delegate,oil-explore] [-Jobs 6] [-Name <片段...>]
# 在给定的工作树里跑 oil-* 技能自带的 unittest（有 tests 目录的才跑），完整输出照常打印，
# 每个技能最后打印一行汇总，供 task.ps1 test 解析：
#   SUITE <技能> ran=<数> failed=<数> skipped=<数> seconds=<秒> OK|FAILED
# 带 -Name 且某技能零匹配时打印：NO_TESTS_MATCHED <技能> <片段>
# 退出码：0 全部通过；1 有失败或符合零匹配失败规则；2 一个测试套件都没找到。
param(
    [string]$Source = (Get-Location).Path,
    [string[]]$Skill = @(),
    [ValidateRange(1, [int]::MaxValue)]
    [int]$Jobs = 6,
    [string[]]$Name = @()
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$py = 'D:\Python311\python.exe'

# 测试不依赖这些环境变量；清掉它们，在 Herdr 终端或 Claude 桌面版里跑结果都一样
foreach ($v in 'PYTHONUTF8', 'PYTHONIOENCODING', 'HC_TERMINAL_ID', 'OIL_DELEGATE_HC', 'OIL_DELEGATE_HC_BIN') {
    Remove-Item "Env:$v" -ErrorAction SilentlyContinue
}

$dirs = @(Get-ChildItem -LiteralPath $Source -Directory -Filter 'oil-*' |
          Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'tests') } |
          Sort-Object Name)
$skillFilter = @($Skill | Where-Object { $null -ne $_ } | ForEach-Object { $_.Split(',', [System.StringSplitOptions]::RemoveEmptyEntries) })
$hasSkillFilter = $Skill.Count -gt 0
if ($hasSkillFilter) { $dirs = @($dirs | Where-Object { $skillFilter -contains $_.Name }) }
if (-not $dirs.Count) { "NO_SUITES 在 $Source 下没有找到带 tests 目录的 oil-* 技能"; exit 2 }

$namePatterns = @($Name | Where-Object { $null -ne $_ } | ForEach-Object { $_.Split(',', [System.StringSplitOptions]::RemoveEmptyEntries) })
$hasNameFilter = $namePatterns.Count -gt 0
$namePatternLabel = $namePatterns -join ','

$discoverPy = @'
import io, json, os, sys, unittest
patterns = sys.argv[1:]
sys.argv = ['-c']
sys.path[0] = os.getcwd()
loader = unittest.TestLoader()
if patterns:
    loader.testNamePatterns = [p if '*' in p else f'*{p}*' for p in patterns]
orig_out = sys.stdout
sys.stdout = io.StringIO()
try:
    suite = loader.discover(start_dir='tests')
finally:
    sys.stdout = orig_out
ids = []
bad = bool(loader.errors)
def walk(s):
    global bad
    for x in s:
        if isinstance(x, unittest.TestSuite):
            walk(x)
        elif (
            isinstance(x, unittest.loader._FailedTest)
            or type(x).__module__ == 'unittest.loader'
            or isinstance(x, unittest.FunctionTestCase)
            or '<locals>' in type(x).__qualname__
        ):
            bad = True
        else:
            ids.append(x.id())
walk(suite)
print(json.dumps({'bad': bad, 'ids': ids}, ensure_ascii=False))
'@

$shardPy = @'
import os, sys, unittest
ids = sys.argv[1:]
sys.argv = ['unittest']
sys.path[0] = os.getcwd()
sys.path.insert(0, os.path.abspath('tests'))
unittest.main(module=None, argv=['unittest', '-v', *ids])
'@

function Start-PythonTask {
    param(
        [string]$WorkingDirectory,
        [string[]]$Arguments
    )
    $psi = [System.Diagnostics.ProcessStartInfo]::new($py)
    $psi.WorkingDirectory = $WorkingDirectory
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    foreach ($a in $Arguments) { $psi.ArgumentList.Add($a) }
    $proc = [System.Diagnostics.Process]::Start($psi)
    return [pscustomobject]@{
        Process = $proc
        OutTask = $proc.StandardOutput.ReadToEndAsync()
        ErrTask = $proc.StandardError.ReadToEndAsync()
    }
}

function Complete-PythonTask {
    param($Handle)
    $Handle.Process.WaitForExit()
    $code = $Handle.Process.ExitCode
    $stdout = $Handle.OutTask.GetAwaiter().GetResult()
    $stderr = $Handle.ErrTask.GetAwaiter().GetResult()
    $Handle.Process.Dispose()
    return [pscustomobject]@{
        ExitCode = $code
        Stdout   = $stdout
        Stderr   = $stderr
    }
}

function Split-OutputLines {
    param([string]$Text)
    if ([string]::IsNullOrEmpty($Text)) { return @() }
    $trimmed = $Text -replace '(\r?\n)$', ''
    if ($trimmed.Length -eq 0) { return @() }
    return @($trimmed -split '\r?\n')
}

function Parse-ShardResult {
    param(
        [string[]]$Lines,
        [int]$ExitCode
    )
    $ranMatch = $Lines | Select-String -Pattern '^Ran (\d+) tests? in' | Select-Object -Last 1
    $ran = if ($ranMatch) { [int]$ranMatch.Matches[0].Groups[1].Value } else { 0 }
    $tail = $Lines | Select-String -Pattern '^(OK|FAILED)\b' | Select-Object -Last 1
    $failed = 0
    $skipped = 0
    if ($tail) {
        foreach ($m in [regex]::Matches($tail.Line, '(failures|errors|skipped)=(\d+)')) {
            if ($m.Groups[1].Value -eq 'skipped') {
                $skipped = [int]$m.Groups[2].Value
            } else {
                $failed += [int]$m.Groups[2].Value
            }
        }
    }
    if ($ExitCode -ne 0 -and $failed -eq 0) { $failed = 1 }   # 套件没跑起来，也算失败
    return [pscustomobject]@{
        Ran      = $ran
        Failed   = $failed
        Skipped  = $skipped
        ExitCode = $ExitCode
        Lines    = $Lines
    }
}

function New-ShardSpec {
    param(
        [int]$SkillIndex,
        [string]$WorkingDirectory,
        [string[]]$Arguments
    )
    return [pscustomobject]@{
        SkillIndex       = $SkillIndex
        WorkingDirectory = $WorkingDirectory
        Arguments        = $Arguments
        Handle           = $null
        StartTime        = [timespan]::Zero
        EndTime          = [timespan]::Zero
        Result           = $null
    }
}

function Get-SkillShards {
    param(
        [int]$SkillIndex,
        [System.IO.DirectoryInfo]$SkillDir,
        [int]$MaxWorkers,
        [string[]]$NamePatterns = @()
    )
    $hasFilter = $NamePatterns.Count -gt 0
    $fallbackList = [System.Collections.Generic.List[string]]::new()
    $fallbackList.AddRange([string[]]@('-X', 'utf8', '-m', 'unittest', 'discover', '-s', 'tests', '-v'))
    if ($hasFilter) {
        foreach ($p in $NamePatterns) { $fallbackList.Add("-k=$p") }
    }
    $fallbackArgs = $fallbackList.ToArray()
    if ($MaxWorkers -eq 1) {
        return @((New-ShardSpec -SkillIndex $SkillIndex -WorkingDirectory $SkillDir.FullName -Arguments $fallbackArgs))
    }

    $discoverArgs = [System.Collections.Generic.List[string]]::new()
    $discoverArgs.AddRange([string[]]@('-X', 'utf8', '-c', $discoverPy))
    if ($hasFilter) {
        foreach ($p in $NamePatterns) { $discoverArgs.Add($p) }
    }
    $h = Start-PythonTask -WorkingDirectory $SkillDir.FullName -Arguments $discoverArgs.ToArray()
    $res = Complete-PythonTask $h
    if ($res.ExitCode -ne 0) {
        return @((New-ShardSpec -SkillIndex $SkillIndex -WorkingDirectory $SkillDir.FullName -Arguments $fallbackArgs))
    }
    $jsonLine = Split-OutputLines $res.Stdout | Where-Object { $_.Trim().Length -gt 0 } | Select-Object -Last 1
    if (-not $jsonLine) {
        return @((New-ShardSpec -SkillIndex $SkillIndex -WorkingDirectory $SkillDir.FullName -Arguments $fallbackArgs))
    }
    try {
        $info = $jsonLine | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return @((New-ShardSpec -SkillIndex $SkillIndex -WorkingDirectory $SkillDir.FullName -Arguments $fallbackArgs))
    }
    $ids = @($info.ids)
    if ($info.bad) {
        return @((New-ShardSpec -SkillIndex $SkillIndex -WorkingDirectory $SkillDir.FullName -Arguments $fallbackArgs))
    }
    if (-not $ids.Count) {
        if ($hasFilter) { return @() }
        return @((New-ShardSpec -SkillIndex $SkillIndex -WorkingDirectory $SkillDir.FullName -Arguments $fallbackArgs))
    }

    $shardCount = [math]::Min($ids.Count, $MaxWorkers * 8)
    $buckets = [System.Collections.Generic.List[object]]::new()
    for ($i = 0; $i -lt $shardCount; $i++) { $buckets.Add([System.Collections.Generic.List[string]]::new()) }
    for ($i = 0; $i -lt $ids.Count; $i++) {
        $buckets[$i % $shardCount].Add([string]$ids[$i])
    }
    $shards = [System.Collections.Generic.List[object]]::new()
    foreach ($b in $buckets) {
        $argv = [System.Collections.Generic.List[string]]::new()
        $argv.Add('-X')
        $argv.Add('utf8')
        $argv.Add('-c')
        $argv.Add($shardPy)
        foreach ($id in $b) { $argv.Add($id) }
        $shards.Add((New-ShardSpec -SkillIndex $SkillIndex -WorkingDirectory $SkillDir.FullName -Arguments $argv.ToArray()))
    }
    return $shards.ToArray()
}

function Write-SkillSummary {
    param($State)
    if ($State.Shards.Count -eq 0) {
        "NO_TESTS_MATCHED $($State.Name) $namePatternLabel"
        $State.NoMatch = $true
        return
    }
    $ran = 0
    $failed = 0
    $skipped = 0
    $skillFailed = $false
    $minStart = $State.Shards[0].StartTime
    $maxEnd = $State.Shards[0].EndTime

    foreach ($sh in $State.Shards) {
        $ran += $sh.Result.Ran
        $failed += $sh.Result.Failed
        $skipped += $sh.Result.Skipped
        if ($sh.Result.ExitCode -ne 0) { $skillFailed = $true }
        if ($sh.StartTime -lt $minStart) { $minStart = $sh.StartTime }
        if ($sh.EndTime -gt $maxEnd) { $maxEnd = $sh.EndTime }
    }
    if ($hasNameFilter -and -not $skillFailed -and $ran -eq 0) {
        "NO_TESTS_MATCHED $($State.Name) $namePatternLabel"
        $State.NoMatch = $true
        return
    }
    foreach ($sh in $State.Shards) {
        foreach ($line in $sh.Result.Lines) { $line }
    }
    if ($skillFailed -and $failed -eq 0) { $failed = 1 }
    $secs = [math]::Round(($maxEnd - $minStart).TotalSeconds, 1)
    $status = if ($skillFailed) { 'FAILED' } else { 'OK' }
    "SUITE $($State.Name) ran=$ran failed=$failed skipped=$skipped seconds=$secs $status"
    $State.Failed = $skillFailed
}

function Flush-CompletedSkills {
    param($SkillStates, $Summary)
    while ($Summary.NextPrintIdx -lt $SkillStates.Count -and
           $SkillStates[$Summary.NextPrintIdx].DoneCount -eq $SkillStates[$Summary.NextPrintIdx].Shards.Count) {
        $st = $SkillStates[$Summary.NextPrintIdx]
        Write-SkillSummary -State $st
        if ($st.Failed) { $Summary.AnyFailed = $true }
        if ($st.NoMatch) { $Summary.NoMatchCount++ }
        $Summary.NextPrintIdx++
    }
}

$skillSpecs = [System.Collections.Generic.List[object]]::new()
foreach ($d in $dirs) {
    $skillSpecs.Add([pscustomobject]@{ Name = $d.Name; Dir = $d })
}
if ($hasSkillFilter -and $hasNameFilter) {
    $foundNames = @($dirs | ForEach-Object { $_.Name })
    $missingSkills = @($skillFilter | Where-Object { $foundNames -notcontains $_ } | Sort-Object -Unique)
    foreach ($m in $missingSkills) {
        $skillSpecs.Add([pscustomobject]@{ Name = $m; Dir = $null })
    }
}
$orderedSpecs = @($skillSpecs | Sort-Object Name)

$skillStates = @(for ($idx = 0; $idx -lt $orderedSpecs.Count; $idx++) {
    $spec = $orderedSpecs[$idx]
    $shards = @(if ($null -ne $spec.Dir) {
        Get-SkillShards -SkillIndex $idx -SkillDir $spec.Dir -MaxWorkers $Jobs -NamePatterns $namePatterns
    })
    [pscustomobject]@{
        Name      = $spec.Name
        Shards    = $shards
        DoneCount = 0
        Failed    = $false
        NoMatch   = $false
    }
})

$globalSw = [System.Diagnostics.Stopwatch]::StartNew()
$pending = [System.Collections.Generic.Queue[object]]::new()
foreach ($st in $skillStates) {
    foreach ($sh in $st.Shards) { $pending.Enqueue($sh) }
}

$active = [System.Collections.Generic.List[object]]::new()
$summary = [pscustomobject]@{
    NextPrintIdx = 0
    AnyFailed    = $false
    NoMatchCount = 0
}

try {
    Flush-CompletedSkills -SkillStates $skillStates -Summary $summary
    while ($pending.Count -gt 0 -or $active.Count -gt 0) {
        while ($active.Count -lt $Jobs -and $pending.Count -gt 0) {
            $sh = $pending.Dequeue()
            $sh.StartTime = $globalSw.Elapsed
            $sh.Handle = Start-PythonTask -WorkingDirectory $sh.WorkingDirectory -Arguments $sh.Arguments
            $active.Add($sh)
        }

        if ($active.Count -gt 0) {
            $progressed = $false
            for ($i = $active.Count - 1; $i -ge 0; $i--) {
                $sh = $active[$i]
                if ($sh.Handle.Process.HasExited) {
                    $res = Complete-PythonTask $sh.Handle
                    $sh.EndTime = $globalSw.Elapsed
                    $sh.Handle = $null
                    $lines = @(Split-OutputLines $res.Stdout) + @(Split-OutputLines $res.Stderr)
                    $sh.Result = Parse-ShardResult -Lines $lines -ExitCode $res.ExitCode
                    $active.RemoveAt($i)
                    $skillStates[$sh.SkillIndex].DoneCount++
                    $progressed = $true
                }
            }

            Flush-CompletedSkills -SkillStates $skillStates -Summary $summary

            if (-not $progressed -and $active.Count -gt 0) {
                $null = $active[0].Handle.Process.WaitForExit(20)
            }
        }
    }
    Flush-CompletedSkills -SkillStates $skillStates -Summary $summary
} finally {
    foreach ($sh in $active) {
        if ($null -ne $sh.Handle) {
            try {
                if (-not $sh.Handle.Process.HasExited) { $sh.Handle.Process.Kill($true) }
            } catch {}
            try { $sh.Handle.Process.Dispose() } catch {}
        }
    }
}

if ($summary.AnyFailed) { exit 1 }
if ($hasNameFilter -and $summary.NoMatchCount -gt 0) {
    if ($hasSkillFilter -or $summary.NoMatchCount -eq $skillStates.Count) { exit 1 }
}
exit 0
