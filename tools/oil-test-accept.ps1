# oil-test.ps1 的回归验收：-Name 过滤、匹配语义、零匹配规则与并行/串行路径。改 oil-test.ps1 后跑一次。
# 用法：pwsh -NoProfile -File <仓库或工作树根目录>\tools\oil-test-accept.ps1（验的是同目录的 oil-test.ps1）
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

$py = 'D:\Python311\python.exe'
$oilTest = Join-Path $PSScriptRoot 'oil-test.ps1'

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) {
        throw "断言失败: $Message"
    }
}

function Assert-Equal {
    param($Actual, $Expected, [string]$Message)
    if ($Actual -cne $Expected) {
        throw "断言失败: $Message (actual=$Actual, expected=$Expected)"
    }
}

function Assert-SequenceEqual {
    param([string[]]$Actual, [string[]]$Expected, [string]$Message)
    $a = [string[]]@($Actual | Sort-Object -CaseSensitive)
    $e = [string[]]@($Expected | Sort-Object -CaseSensitive)
    $mismatch = ($a.Count -ne $e.Count)
    if (-not $mismatch) {
        for ($i = 0; $i -lt $a.Count; $i++) {
            if (-not [string]::Equals($a[$i], $e[$i], [System.StringComparison]::Ordinal)) {
                $mismatch = $true
                break
            }
        }
    }
    if ($mismatch) {
        $aStr = $a -join ', '
        $eStr = $e -join ', '
        throw "断言失败: $Message`n  actual  : [$aStr]`n  expected: [$eStr]"
    }
}

function Write-Utf8NoBom {
    param([string]$Path, [string]$Content)
    $dir = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    $norm = $Content -replace "`r`n", "`n"
    [System.IO.File]::WriteAllText($Path, $norm, [System.Text.UTF8Encoding]::new($false))
}

function Get-OracleIds {
    param(
        [string]$SkillDir,
        [string[]]$Patterns = @()
    )
    $ranDir = Join-Path ([System.IO.Path]::GetTempPath()) ("t21_oracle_" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $ranDir | Out-Null
    $prevRanDir = $env:ACCEPT_RAN_DIR
    $env:ACCEPT_RAN_DIR = $ranDir
    try {
        $argv = [System.Collections.Generic.List[string]]::new()
        $argv.AddRange([string[]]@('-X', 'utf8', '-m', 'unittest', 'discover', '-s', 'tests', '-v'))
        foreach ($p in $Patterns) { $argv.Add("-k=$p") }
        Push-Location $SkillDir
        try {
            $out = & $py @argv 2>&1
            $code = $LASTEXITCODE
        } finally {
            Pop-Location
        }
        $ranFiles = @(Get-ChildItem -LiteralPath $ranDir -File -ErrorAction SilentlyContinue)
        $executedIds = @(foreach ($f in $ranFiles) { ([System.IO.File]::ReadAllText($f.FullName)).Trim() })
        $verboseIds = @()
        foreach ($line in $out) {
            $s = [string]$line
            if ($s -cmatch '^test_\S+\s+\(([^)]+)\)\s+\.\.\.\s+(ok|FAIL|ERROR|skipped)') {
                $verboseIds += $matches[1]
            }
        }
        return [pscustomobject]@{
            ExitCode    = $code
            ExecutedIds = $executedIds
            VerboseIds  = $verboseIds
            Lines       = @($out | ForEach-Object { [string]$_ })
        }
    } finally {
        if ($null -eq $prevRanDir) { Remove-Item Env:ACCEPT_RAN_DIR -ErrorAction SilentlyContinue }
        else { $env:ACCEPT_RAN_DIR = $prevRanDir }
        Remove-Item -LiteralPath $ranDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-OilTestProcess {
    param(
        [string]$Source,
        [string]$SkillArg = '',
        [string]$NameArg = '',
        [int]$Jobs = 4
    )
    $ranDir = Join-Path ([System.IO.Path]::GetTempPath()) ("t21_ran_" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $ranDir | Out-Null
    $prevRanDir = $env:ACCEPT_RAN_DIR
    $env:ACCEPT_RAN_DIR = $ranDir
    try {
        $argv = [System.Collections.Generic.List[string]]::new()
        $argv.AddRange([string[]]@('-NoProfile', '-File', $oilTest, '-Source', $Source, '-Jobs', [string]$Jobs))
        if ($SkillArg) { $argv.AddRange([string[]]@('-Skill', $SkillArg)) }
        if ($NameArg) { $argv.AddRange([string[]]@('-Name', $NameArg)) }
        $out = & pwsh @argv 2>&1
        $code = $LASTEXITCODE
        $ranFiles = @(Get-ChildItem -LiteralPath $ranDir -File -ErrorAction SilentlyContinue)
        $executedIds = @(foreach ($f in $ranFiles) { ([System.IO.File]::ReadAllText($f.FullName)).Trim() })
        $lines = @($out | ForEach-Object { [string]$_ })
        $verboseIds = @()
        foreach ($s in $lines) {
            if ($s -cmatch '^test_\S+\s+\(([^)]+)\)\s+\.\.\.\s+(ok|FAIL|ERROR|skipped)') {
                $verboseIds += $matches[1]
            }
        }
        return [pscustomobject]@{
            ExitCode    = $code
            Lines       = $lines
            ExecutedIds = $executedIds
            VerboseIds  = $verboseIds
        }
    } finally {
        if ($null -eq $prevRanDir) { Remove-Item Env:ACCEPT_RAN_DIR -ErrorAction SilentlyContinue }
        else { $env:ACCEPT_RAN_DIR = $prevRanDir }
        Remove-Item -LiteralPath $ranDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-OilTestDirect {
    param(
        [string]$Source,
        [string[]]$Skills = @(),
        [string[]]$Names = @(),
        [int]$Jobs = 4
    )
    $ranDir = Join-Path ([System.IO.Path]::GetTempPath()) ("t21_dir_" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $ranDir | Out-Null
    $prevRanDir = $env:ACCEPT_RAN_DIR
    $env:ACCEPT_RAN_DIR = $ranDir
    try {
        $out = & pwsh -NoProfile -Command {
            param($scriptPath, $src, $sk, $nm, $j)
            $params = @{ Source = $src; Jobs = $j }
            if ($sk.Count) { $params.Skill = $sk }
            if ($nm.Count) { $params.Name = $nm }
            & $scriptPath @params
            exit $LASTEXITCODE
        } -args $oilTest, $Source, $Skills, $Names, $Jobs 2>&1
        $code = $LASTEXITCODE
        $ranFiles = @(Get-ChildItem -LiteralPath $ranDir -File -ErrorAction SilentlyContinue)
        $executedIds = @(foreach ($f in $ranFiles) { ([System.IO.File]::ReadAllText($f.FullName)).Trim() })
        $lines = @($out | ForEach-Object { [string]$_ })
        return [pscustomobject]@{
            ExitCode    = $code
            Lines       = $lines
            ExecutedIds = $executedIds
        }
    } finally {
        if ($null -eq $prevRanDir) { Remove-Item Env:ACCEPT_RAN_DIR -ErrorAction SilentlyContinue }
        else { $env:ACCEPT_RAN_DIR = $prevRanDir }
        Remove-Item -LiteralPath $ranDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-OilTestPositional {
    param(
        [string]$Source,
        [string]$SkillArg,
        [int]$Jobs
    )
    $ranDir = Join-Path ([System.IO.Path]::GetTempPath()) ("t21_pos_" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $ranDir | Out-Null
    $prevRanDir = $env:ACCEPT_RAN_DIR
    $env:ACCEPT_RAN_DIR = $ranDir
    try {
        $out = & pwsh -NoProfile -Command {
            param($scriptPath, $src, $sk, $j)
            & $scriptPath $src $sk $j
            exit $LASTEXITCODE
        } -args $oilTest, $Source, $SkillArg, $Jobs 2>&1
        $code = $LASTEXITCODE
        $ranFiles = @(Get-ChildItem -LiteralPath $ranDir -File -ErrorAction SilentlyContinue)
        $executedIds = @(foreach ($f in $ranFiles) { ([System.IO.File]::ReadAllText($f.FullName)).Trim() })
        $lines = @($out | ForEach-Object { [string]$_ })
        return [pscustomobject]@{
            ExitCode    = $code
            Lines       = $lines
            ExecutedIds = $executedIds
        }
    } finally {
        if ($null -eq $prevRanDir) { Remove-Item Env:ACCEPT_RAN_DIR -ErrorAction SilentlyContinue }
        else { $env:ACCEPT_RAN_DIR = $prevRanDir }
        Remove-Item -LiteralPath $ranDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("t21_accept_" + [guid]::NewGuid().ToString('N'))
$tmpBadRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("t21_accept_bad_" + [guid]::NewGuid().ToString('N'))

try {
    $recordHelper = @'
import os, pathlib, unittest, uuid

def record(case):
    d = os.environ.get('ACCEPT_RAN_DIR')
    if d:
        pathlib.Path(d, f'{case.id()}__{os.getpid()}__{uuid.uuid4().hex}.ran').write_text(case.id(), encoding='utf-8')
'@

    Write-Utf8NoBom (Join-Path $tmpRoot 'oil-alpha\tests\helper.py') $recordHelper
    Write-Utf8NoBom (Join-Path $tmpRoot 'oil-alpha\tests\test_alpha.py') @'
import unittest
from helper import record

class CaseAlpha(unittest.TestCase):
    def test_ExactCase(self):
        record(self)

    def test_exactcase(self):
        record(self)

    def test_mid_star_end(self):
        record(self)

    def test_alpha_only(self):
        record(self)

    @unittest.skip('demo skipped test')
    def test_skipped_demo(self):
        record(self)

class ClassOnlyMatch(unittest.TestCase):
    def test_one(self):
        record(self)

    def test_two(self):
        record(self)

class FailSuite(unittest.TestCase):
    def test_will_fail(self):
        record(self)
        self.fail('expected failure')

    def test_will_pass(self):
        record(self)
'@
    Write-Utf8NoBom (Join-Path $tmpRoot 'oil-alpha\tests\sub\__init__.py') ''
    Write-Utf8NoBom (Join-Path $tmpRoot 'oil-alpha\tests\sub\test_nested.py') @'
import unittest
from helper import record

class NestedCase(unittest.TestCase):
    def test_sub_item(self):
        record(self)
'@

    Write-Utf8NoBom (Join-Path $tmpRoot 'oil-beta\tests\helper.py') $recordHelper
    Write-Utf8NoBom (Join-Path $tmpRoot 'oil-beta\tests\test_beta.py') @'
import unittest
from helper import record

class CaseBeta(unittest.TestCase):
    def test_beta_only(self):
        record(self)

    def test_ExactCase(self):
        record(self)

    def test_beta_second(self):
        record(self)
'@

    Write-Utf8NoBom (Join-Path $tmpRoot 'oil-gamma\tests\helper.py') $recordHelper
    Write-Utf8NoBom (Join-Path $tmpRoot 'oil-gamma\tests\test_gamma.py') @'
import unittest
from helper import record

class CaseGamma(unittest.TestCase):
    def test_gamma_only(self):
        record(self)

    def test_gamma_second(self):
        record(self)
'@

    Write-Utf8NoBom (Join-Path $tmpRoot 'oil-notests\SKILL.md') "# skill without tests dir`n"

    Write-Utf8NoBom (Join-Path $tmpBadRoot 'oil-bad\tests\helper.py') $recordHelper
    Write-Utf8NoBom (Join-Path $tmpBadRoot 'oil-bad\tests\test_broken.py') "import nonexistent_module_t21_accept`n"
    Write-Utf8NoBom (Join-Path $tmpBadRoot 'oil-bad\tests\test_ok.py') @'
import unittest
from helper import record

class OkCase(unittest.TestCase):
    def test_ok_item(self):
        record(self)

    def test_miss_item(self):
        record(self)
'@

    $alphaDir = Join-Path $tmpRoot 'oil-alpha'
    $betaDir = Join-Path $tmpRoot 'oil-beta'
    $gammaDir = Join-Path $tmpRoot 'oil-gamma'

    $passed = 0
    function Run-Check {
        param([string]$Label, [scriptblock]$Body)
        & $Body
        $script:passed++
        "[PASS] $Label"
    }

    # 1. 与 unittest -k 对照：大小写、* 通配符、多片段、仅类名、跳过用例、失败用例
    $oracleCases = @(
        @{ Label = '大小写区分-大写 ExactCase'; NameArg = 'ExactCase'; Patterns = @('ExactCase'); ExpectedExit = 0; ExpectedRan = 1; ExpectedFailed = 0; ExpectedSkipped = 0 },
        @{ Label = '大小写区分-小写 exactcase'; NameArg = 'exactcase'; Patterns = @('exactcase'); ExpectedExit = 0; ExpectedRan = 1; ExpectedFailed = 0; ExpectedSkipped = 0 },
        @{ Label = '通配符 *-带前导 * 匹配中间与末尾'; NameArg = '*mid_*_end'; Patterns = @('*mid_*_end'); ExpectedExit = 0; ExpectedRan = 1; ExpectedFailed = 0; ExpectedSkipped = 0 },
        @{ Label = '通配符 *-完整 ID 模式'; NameArg = 'test_alpha.*two'; Patterns = @('test_alpha.*two'); ExpectedExit = 0; ExpectedRan = 1; ExpectedFailed = 0; ExpectedSkipped = 0 },
        @{ Label = '多片段 pwsh -File 逗号拆分'; NameArg = 'exactcase,test_sub_item'; Patterns = @('exactcase', 'test_sub_item'); ExpectedExit = 0; ExpectedRan = 2; ExpectedFailed = 0; ExpectedSkipped = 0 },
        @{ Label = '只匹配类名的片段'; NameArg = 'ClassOnlyMatch'; Patterns = @('ClassOnlyMatch'); ExpectedExit = 0; ExpectedRan = 2; ExpectedFailed = 0; ExpectedSkipped = 0 },
        @{ Label = '匹配到 skipped 用例不误判零匹配'; NameArg = 'test_skipped_demo'; Patterns = @('test_skipped_demo'); ExpectedExit = 0; ExpectedRan = 1; ExpectedFailed = 0; ExpectedSkipped = 1 },
        @{ Label = '命中失败用例退出非零'; NameArg = 'test_will_fail'; Patterns = @('test_will_fail'); ExpectedExit = 1; ExpectedRan = 1; ExpectedFailed = 1; ExpectedSkipped = 0 },
        @{ Label = '命中失败用例的通过兄弟用例'; NameArg = 'test_will_pass'; Patterns = @('test_will_pass'); ExpectedExit = 0; ExpectedRan = 1; ExpectedFailed = 0; ExpectedSkipped = 0 }
    )

    foreach ($c in $oracleCases) {
        $oracle = Get-OracleIds -SkillDir $alphaDir -Patterns $c.Patterns
        foreach ($jobs in @(4, 1)) {
            Run-Check "$($c.Label) (Jobs=$jobs)" {
                $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-alpha' -NameArg $c.NameArg -Jobs $jobs
                Assert-Equal $res.ExitCode $c.ExpectedExit "退出码不符"
                Assert-SequenceEqual $res.ExecutedIds $oracle.ExecutedIds "实际执行的用例 ID 与 unittest -k 不一致"
                Assert-SequenceEqual $res.VerboseIds $oracle.VerboseIds "详细输出中的用例 ID 与 unittest -k 不一致"
                Assert-True (-not ($res.Lines -cmatch '^NO_TESTS_MATCHED\b')) "不应该输出 NO_TESTS_MATCHED"
                $statusWord = if ($c.ExpectedExit -eq 0) { 'OK' } else { 'FAILED' }
                $suiteLine = @($res.Lines | Where-Object { $_ -cmatch '^SUITE oil-alpha ' })
                Assert-Equal $suiteLine.Count 1 "应输出 1 行 SUITE oil-alpha"
                Assert-True ($suiteLine[0] -cmatch "^SUITE oil-alpha ran=$($c.ExpectedRan) failed=$($c.ExpectedFailed) skipped=$($c.ExpectedSkipped) seconds=[0-9.]+ $statusWord`$") "SUITE 行格式不对: $($suiteLine[0])"
            }
        }
    }

    # 2. 含 * 但未匹配完整 ID（与错误包 *...* 或纯子串实现区分）
    foreach ($jobs in @(4, 1)) {
        Run-Check "通配符 *-不含前导 * 的类名片段应零匹配 (Jobs=$jobs)" {
            $oracle = Get-OracleIds -SkillDir $alphaDir -Patterns @('CaseAlpha.*_end')
            Assert-Equal $oracle.ExecutedIds.Count 0 "oracle 应为空"
            $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-alpha' -NameArg 'CaseAlpha.*_end' -Jobs $jobs
            Assert-Equal $res.ExitCode 1 "带 -Skill 零匹配应退出 1"
            Assert-Equal $res.ExecutedIds.Count 0 "不应运行任何用例"
            Assert-True (($res.Lines -ccontains 'NO_TESTS_MATCHED oil-alpha CaseAlpha.*_end')) "缺少 NO_TESTS_MATCHED 行"
            Assert-True (-not ($res.Lines -cmatch '^SUITE ')) "零匹配不应输出 SUITE 行"
        }

        Run-Check "通配符 *-不含前导 * 的方法片段应零匹配 (Jobs=$jobs)" {
            $oracle = Get-OracleIds -SkillDir $alphaDir -Patterns @('mid_*_end')
            Assert-Equal $oracle.ExecutedIds.Count 0 "oracle 应为空"
            $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-alpha' -NameArg 'mid_*_end' -Jobs $jobs
            Assert-Equal $res.ExitCode 1 "带 -Skill 零匹配应退出 1"
            Assert-Equal $res.ExecutedIds.Count 0 "不应运行任何用例"
            Assert-True (($res.Lines -ccontains 'NO_TESTS_MATCHED oil-alpha mid_*_end')) "缺少 NO_TESTS_MATCHED 行"
            Assert-True (-not ($res.Lines -cmatch '^SUITE ')) "零匹配不应输出 SUITE 行"
        }
    }

    # 3. PowerShell 原生数组传参（非逗号字符串）
    foreach ($jobs in @(4, 1)) {
        Run-Check "PowerShell 数组传 -Name a,b (Jobs=$jobs)" {
            $oracle = Get-OracleIds -SkillDir $alphaDir -Patterns @('exactcase', 'test_sub_item')
            $res = Invoke-OilTestDirect -Source $tmpRoot -Skills @('oil-alpha') -Names @('exactcase', 'test_sub_item') -Jobs $jobs
            Assert-Equal $res.ExitCode 0 "退出码应为 0"
            Assert-SequenceEqual $res.ExecutedIds $oracle.ExecutedIds "数组传参 ID 集合不符"
        }
    }

    # 4. 三种零匹配情况
    foreach ($jobs in @(4, 1)) {
        Run-Check "零匹配1a-单 -Skill 零匹配退出 1 (Jobs=$jobs)" {
            $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-beta' -NameArg 'miss_x' -Jobs $jobs
            Assert-Equal $res.ExitCode 1 "单 -Skill 零匹配应退出 1"
            Assert-Equal $res.ExecutedIds.Count 0 "不应执行任何用例"
            Assert-Equal (($res.Lines | Where-Object { $_ -cmatch '^NO_TESTS_MATCHED ' }).Count) 1 "应只打印 1 行 NO_TESTS_MATCHED"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-beta miss_x') "NO_TESTS_MATCHED 内容不符"
            Assert-True (-not ($res.Lines -cmatch '^SUITE ')) "零匹配不应输出 SUITE 行"
            Assert-True (-not ($res.Lines -cmatch '^Ran 0 tests')) "零匹配不应输出 Ran 0 tests"
        }

        Run-Check "零匹配1b-多 -Skill 其中一个零匹配退出 1 (Jobs=$jobs)" {
            $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-beta,oil-gamma' -NameArg 'test_beta_only' -Jobs $jobs
            Assert-Equal $res.ExitCode 1 "点名技能任一零匹配应退出 1"
            Assert-SequenceEqual $res.ExecutedIds @('test_beta.CaseBeta.test_beta_only') "oil-beta 应正常跑匹配用例"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-gamma test_beta_only') "oil-gamma 应打印 NO_TESTS_MATCHED"
            Assert-True (@($res.Lines -cmatch '^SUITE oil-beta ran=1 failed=0 skipped=0 ').Count -eq 1) "oil-beta 应输出 SUITE"
            Assert-True (-not ($res.Lines -cmatch '^SUITE oil-gamma ')) "oil-gamma 不应输出 SUITE"
        }

        Run-Check "零匹配2a-不带 -Skill 部分命中退出 0 (Jobs=$jobs)" {
            $res = Invoke-OilTestProcess -Source $tmpRoot -NameArg 'test_beta_only' -Jobs $jobs
            Assert-Equal $res.ExitCode 0 "不带 -Skill 部分命中应退出 0"
            Assert-SequenceEqual $res.ExecutedIds @('test_beta.CaseBeta.test_beta_only') "只应跑 oil-beta 的命中用例"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-alpha test_beta_only') "oil-alpha 应打印 NO_TESTS_MATCHED"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-gamma test_beta_only') "oil-gamma 应打印 NO_TESTS_MATCHED"
            Assert-True (-not ($res.Lines -cmatch '^SUITE oil-(alpha|gamma) ')) "零匹配技能不应输出 SUITE"
            Assert-True (-not ($res.Lines -cmatch '^Ran 0 tests')) "零匹配技能不应输出 Ran 0 tests"
            Assert-True (@($res.Lines -cmatch '^SUITE oil-beta ran=1 failed=0 skipped=0 ').Count -eq 1) "oil-beta 应输出 SUITE"
        }

        Run-Check "零匹配2b-不带 -Skill 命中失败用例且其余零匹配仍退出 1 (Jobs=$jobs)" {
            $res = Invoke-OilTestProcess -Source $tmpRoot -NameArg 'test_will_fail' -Jobs $jobs
            Assert-Equal $res.ExitCode 1 "命中失败用例应退出 1"
            Assert-SequenceEqual $res.ExecutedIds @('test_alpha.FailSuite.test_will_fail') "只应跑 test_will_fail"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-beta test_will_fail') "oil-beta 应打印 NO_TESTS_MATCHED"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-gamma test_will_fail') "oil-gamma 应打印 NO_TESTS_MATCHED"
        }

        Run-Check "零匹配3-不带 -Skill 全部零匹配退出 1 (Jobs=$jobs)" {
            $res = Invoke-OilTestProcess -Source $tmpRoot -NameArg 'miss_a,miss_b' -Jobs $jobs
            Assert-Equal $res.ExitCode 1 "全部零匹配应退出 1"
            Assert-Equal $res.ExecutedIds.Count 0 "不应执行任何用例"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-alpha miss_a,miss_b') "oil-alpha 缺少 NO_TESTS_MATCHED"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-beta miss_a,miss_b') "oil-beta 缺少 NO_TESTS_MATCHED"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-gamma miss_a,miss_b') "oil-gamma 缺少 NO_TESTS_MATCHED"
            Assert-True (-not ($res.Lines -cmatch '^SUITE ')) "全部零匹配不应输出 SUITE"
        }
    }

    # 5. 不带 -Name 基线不变
    foreach ($jobs in @(4, 1)) {
        Run-Check "不带 -Name 全量运行 (Jobs=$jobs)" {
            $oracleBeta = Get-OracleIds -SkillDir $betaDir
            $oracleGamma = Get-OracleIds -SkillDir $gammaDir
            $expectedAll = @($oracleBeta.ExecutedIds) + @($oracleGamma.ExecutedIds)
            $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-beta,oil-gamma' -Jobs $jobs
            Assert-Equal $res.ExitCode 0 "全量通过应退出 0"
            Assert-SequenceEqual $res.ExecutedIds $expectedAll "不带 -Name 应跑完全部用例"
            Assert-True (-not ($res.Lines -cmatch '^NO_TESTS_MATCHED ')) "不带 -Name 不应出现 NO_TESTS_MATCHED"
            Assert-True (@($res.Lines -cmatch '^SUITE oil-beta ran=3 failed=0 skipped=0 ').Count -eq 1) "oil-beta SUITE 汇总不对"
            Assert-True (@($res.Lines -cmatch '^SUITE oil-gamma ran=2 failed=0 skipped=0 ').Count -eq 1) "oil-gamma SUITE 汇总不对"
        }
    }

    # 6. 发现期异常回退（bad=True）时，-Jobs 4 仍按 -Name 过滤且不掩盖导入错误
    Run-Check "发现期异常回退仍过滤并报告错误 (Jobs=4)" {
        $res = Invoke-OilTestProcess -Source $tmpBadRoot -SkillArg 'oil-bad' -NameArg 'test_ok_item' -Jobs 4
        Assert-Equal $res.ExitCode 1 "导入错误应退出 1"
        Assert-SequenceEqual $res.ExecutedIds @('test_ok.OkCase.test_ok_item') "回退后仍应只跑过滤命中的有效用例"
        Assert-True (@($res.Lines -cmatch '^SUITE oil-bad ran=2 failed=1 skipped=0 .* FAILED$').Count -eq 1) "导入错误应计入 FAILED"
    }

    # 7. 旧位置参数：& oil-test.ps1 <根目录> <技能> 1 按 Jobs=1 跑完整个技能
    Run-Check "旧位置参数 <根目录> <技能> 1 跑全量" {
        $oracleBeta = Get-OracleIds -SkillDir $betaDir
        $res = Invoke-OilTestPositional -Source $tmpRoot -SkillArg 'oil-beta' -Jobs 1
        Assert-Equal $res.ExitCode 0 "位置参数跑全量应退出 0"
        Assert-SequenceEqual $res.ExecutedIds $oracleBeta.ExecutedIds "位置参数应跑完 oil-beta 全部用例"
        Assert-True (-not ($res.Lines -cmatch '^NO_TESTS_MATCHED ')) "位置参数不应触发 NO_TESTS_MATCHED"
        Assert-True (@($res.Lines -cmatch '^SUITE oil-beta ran=3 failed=0 skipped=0 ').Count -eq 1) "oil-beta SUITE 汇总不对"
    }

    # 8. 点名含无 tests 目录或不存在技能时的 -Name 规则
    foreach ($jobs in @(4, 1)) {
        Run-Check "点名混合可运行技能与无 tests 技能且带 -Name 退出 1 (Jobs=$jobs)" {
            $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-beta,oil-notests' -NameArg 'test_beta_only' -Jobs $jobs
            Assert-Equal $res.ExitCode 1 "混合无 tests 技能应退出 1"
            Assert-SequenceEqual $res.ExecutedIds @('test_beta.CaseBeta.test_beta_only') "oil-beta 应正常运行命中用例"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-notests test_beta_only') "无 tests 技能应输出 NO_TESTS_MATCHED"
            Assert-True (@($res.Lines -cmatch '^SUITE oil-beta ran=1 failed=0 skipped=0 ').Count -eq 1) "oil-beta 应输出 SUITE"
            Assert-True (-not ($res.Lines -cmatch '^SUITE oil-notests ')) "无 tests 技能不应输出 SUITE"
        }

        Run-Check "点名混合可运行技能与不存在目录技能且带 -Name 退出 1 (Jobs=$jobs)" {
            $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-beta,oil-missing-dir' -NameArg 'test_beta_only' -Jobs $jobs
            Assert-Equal $res.ExitCode 1 "混合不存在目录技能应退出 1"
            Assert-SequenceEqual $res.ExecutedIds @('test_beta.CaseBeta.test_beta_only') "oil-beta 应正常运行命中用例"
            Assert-True ($res.Lines -ccontains 'NO_TESTS_MATCHED oil-missing-dir test_beta_only') "不存在目录技能应输出 NO_TESTS_MATCHED"
        }
    }

    Run-Check "点名全无 tests 目录且带 -Name 保持 NO_SUITES 退出 2" {
        $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-notests' -NameArg 'test_beta_only' -Jobs 4
        Assert-Equal $res.ExitCode 2 "点名全无测试套件应退出 2"
        Assert-True (@($res.Lines -cmatch '^NO_SUITES ').Count -eq 1) "应输出 NO_SUITES"
        Assert-True (-not ($res.Lines -cmatch '^NO_TESTS_MATCHED ')) "不应输出 NO_TESTS_MATCHED"
    }

    Run-Check "点名混合可运行技能与无 tests 技能但不带 -Name 行为不变" {
        $oracleBeta = Get-OracleIds -SkillDir $betaDir
        $res = Invoke-OilTestProcess -Source $tmpRoot -SkillArg 'oil-beta,oil-notests' -Jobs 4
        Assert-Equal $res.ExitCode 0 "不带 -Name 时应退出 0"
        Assert-SequenceEqual $res.ExecutedIds $oracleBeta.ExecutedIds "oil-beta 应跑完全部用例"
        Assert-True (-not ($res.Lines -cmatch '^NO_TESTS_MATCHED ')) "不带 -Name 不应输出 NO_TESTS_MATCHED"
    }

    "ALL_ACCEPTANCE_CHECKS_PASSED total=$passed"
} finally {
    Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $tmpBadRoot -Recurse -Force -ErrorAction SilentlyContinue
}
