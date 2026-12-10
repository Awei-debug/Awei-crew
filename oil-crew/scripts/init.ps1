# 初始化项目的 oil-crew 工具目录（建目录、写 crew.json 和 oil-delegate\config.json、检查本机前提）。
# 只检查，不安装，不改仓库里的 AGENTS.md；已有文件/目录不覆盖，重复运行只补缺的。
# 用法：pwsh -NoProfile -File <oil-crew>\scripts\init.ps1 -Root <工具目录> -Repo <仓库> [其他参数] [-DryRun]
param(
    [Parameter(Mandatory)][string]$Root,
    [Parameter(Mandatory)][string]$Repo,
    [string]$MainBranch = '',
    [string]$Python = '',
    [string]$TestCommand = '',
    [string]$TestFilePattern = '(^|/)tests/[^/]+\.py$',
    [string]$TestNamePattern = '^\s*def (test\w*)\s*\(',
    [string]$AssertPattern = '(self\.assert\w*\s*\(|^\s*assert\s)',
    [switch]$NoTestRules,
    [string]$Rules = '工作树里的 `{{WT}}\AGENTS.md`',
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

$origCwd = (Get-Location).Path
function Resolve-Abs([string]$PathValue, [string]$BaseDir) {
    if ([IO.Path]::IsPathRooted($PathValue)) { return [IO.Path]::GetFullPath($PathValue) }
    [IO.Path]::GetFullPath((Join-Path $BaseDir $PathValue))
}

function Write-Utf8NoBomLf([string]$Path, [string]$Text) {
    $lf = ($Text -replace "`r`n", "`n").TrimEnd("`n") + "`n"
    [IO.File]::WriteAllText($Path, $lf, [Text.UTF8Encoding]::new($false))
}

function Test-PythonExe([string]$Candidate) {
    if (-not $Candidate) { return $false }
    try {
        $ErrorActionPreference = 'Continue'
        $ver = @(& $Candidate -I -c "import sys; print(int(sys.version_info >= (3, 10)))" 2>$null)
        return ($LASTEXITCODE -eq 0 -and ($ver -join '').Trim() -eq '1')
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = 'Stop'
    }
}

function Find-Python3 {
    $seen = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $candidates = [System.Collections.Generic.List[string]]::new()
    foreach ($name in 'python', 'python3') {
        foreach ($cmd in @(Get-Command -Name $name -All -ErrorAction SilentlyContinue)) {
            if ($cmd.Source -and $seen.Add($cmd.Source)) { $candidates.Add($cmd.Source) }
        }
    }
    # 优先尝试非 WindowsApps 存根的可执行文件
    $ordered = @($candidates | Where-Object { $_ -notmatch '\\WindowsApps\\python.*\.exe$' }) +
               @($candidates | Where-Object { $_ -match '\\WindowsApps\\python.*\.exe$' })
    foreach ($c in $ordered) {
        if (Test-PythonExe $c) { return $c }
    }
    ''
}

try {
    $Root = Resolve-Abs $Root $origCwd
    $Repo = Resolve-Abs $Repo $origCwd

    $gitCmd = Get-Command -Name 'git' -ErrorAction SilentlyContinue
    $hasGit = $false
    if ($gitCmd) {
        $ErrorActionPreference = 'Continue'
        & $gitCmd.Source --version *> $null
        $hasGit = ($LASTEXITCODE -eq 0)
        $ErrorActionPreference = 'Stop'
    }

    $isGitRepo = $false
    if ($hasGit -and (Test-Path -LiteralPath $Repo -PathType Container)) {
        $ErrorActionPreference = 'Continue'
        $gitDir = @(& $gitCmd.Source -C $Repo rev-parse --git-dir 2>$null)
        $isGitRepo = ($LASTEXITCODE -eq 0 -and $gitDir.Count -gt 0)
        $ErrorActionPreference = 'Stop'
    }

    if ($MainBranch) {
        $MainBranch = $MainBranch.Trim()
        if (-not $MainBranch) { throw '-MainBranch 不能为空' }
    } elseif ($isGitRepo) {
        $ErrorActionPreference = 'Continue'
        & $gitCmd.Source -C $Repo show-ref --verify --quiet 'refs/heads/master' 2>$null
        if ($LASTEXITCODE -eq 0) {
            $MainBranch = 'master'
        } else {
            & $gitCmd.Source -C $Repo show-ref --verify --quiet 'refs/heads/main' 2>$null
            if ($LASTEXITCODE -eq 0) {
                $MainBranch = 'main'
            } else {
                $sym = @(& $gitCmd.Source -C $Repo symbolic-ref --short HEAD 2>$null)
                if ($LASTEXITCODE -eq 0 -and $sym.Count -and "$($sym[0])".Trim()) {
                    $MainBranch = "$($sym[0])".Trim()
                } else {
                    $MainBranch = 'master'
                }
            }
        }
        $ErrorActionPreference = 'Stop'
    } else {
        $MainBranch = 'master'
    }

    $pyForConfig = ''
    $pyOk = $false
    if ($Python) {
        $pyForConfig = $Python.Trim()
        if (-not [IO.Path]::IsPathRooted($pyForConfig) -and ($pyForConfig.Contains('\') -or $pyForConfig.Contains('/'))) {
            $pyForConfig = Resolve-Abs $pyForConfig $origCwd
        }
        $pyOk = Test-PythonExe $pyForConfig
    } else {
        $foundPy = Find-Python3
        if ($foundPy) {
            $pyForConfig = $foundPy
            $pyOk = $true
        } else {
            $pyForConfig = 'python'
            $pyOk = $false
        }
    }

    if (-not $TestCommand) {
        $TestCommand = '& "{{PYTHON}}" -X utf8 -m unittest discover -s tests'
    }

    $testRulesObj = $null
    if (-not $NoTestRules) {
        $fp = $TestFilePattern
        $np = $TestNamePattern
        $ap = $AssertPattern
        if ($fp -or $np) {
            if (-not $fp -or -not $np) { throw '配置测试识别规则时必须同时提供 -TestFilePattern 和 -TestNamePattern（或传 -NoTestRules）' }
            try {
                $null = [regex]::new($fp)
                $null = [regex]::new($np)
                if ($ap) { $null = [regex]::new($ap) }
            } catch {
                throw "测试识别规则正则表达式无效：$($_.Exception.Message)"
            }
            $testRulesObj = [ordered]@{
                file_pattern = $fp
                name_pattern = $np
            }
            if ($ap) { $testRulesObj.assert_pattern = $ap }
        }
    }

    $crewObj = [ordered]@{
        schema_version       = 1
        repo                 = $Repo
        main_branch          = $MainBranch
        python               = $pyForConfig
        test_command         = $TestCommand
        test_timeout_seconds = 1200
        rules                = $Rules
        test_rules           = $testRulesObj
    }

    $delegateCfgObj = [ordered]@{
        schema_version  = 1
        onboarded       = $true
        enabled_runners = @('antigravity', 'codex')
        default_runner  = $null
        runner_paths    = [ordered]@{}
        runner_models   = [ordered]@{
            antigravity = 'gemini-4-hydrogen-xhigh'
            codex       = 'gpt-6.2-sol'
        }
        runner_efforts  = [ordered]@{
            codex = 'xhigh'
        }
        roles           = [ordered]@{
            implement = @('antigravity')
            review    = @('codex')
            critique  = @('codex')
            diagnose  = @('codex', 'host')
        }
    }

    $dirs = @(
        $Root,
        (Join-Path $Root 'tasks'),
        (Join-Path $Root 'wt'),
        (Join-Path $Root 'oil-delegate')
    )
    foreach ($d in $dirs) {
        if (Test-Path -LiteralPath $d -PathType Leaf) { throw "$d 已存在且是文件，无法作为目录" }
        if (Test-Path -LiteralPath $d -PathType Container) {
            "EXISTS dir $d"
        } elseif ($DryRun) {
            "WOULD_CREATE dir $d"
        } else {
            New-Item -ItemType Directory -Force -Path $d | Out-Null
            "CREATED dir $d"
        }
    }

    $files = @(
        @{ Path = (Join-Path $Root 'crew.json'); Content = ($crewObj | ConvertTo-Json -Depth 5) },
        @{ Path = (Join-Path $Root 'oil-delegate\config.json'); Content = ($delegateCfgObj | ConvertTo-Json -Depth 5) }
    )
    foreach ($f in $files) {
        $p = $f.Path
        if (Test-Path -LiteralPath $p -PathType Container) { throw "$p 已存在且是目录，无法写为文件" }
        if (Test-Path -LiteralPath $p -PathType Leaf) {
            "EXISTS file $p（不覆盖）"
        } elseif ($DryRun) {
            "WOULD_WRITE file $p"
        } else {
            Write-Utf8NoBomLf $p $f.Content
            "CREATED file $p"
        }
    }

    # 检查本机前提（只检查，不安装，不改 AGENTS.md）
    $missing = [System.Collections.Generic.List[string]]::new()
    if ($PSVersionTable.PSVersion.Major -lt 7) {
        $missing.Add("MISSING pwsh7：当前 PowerShell 版本是 $($PSVersionTable.PSVersion)，需要 pwsh 7+")
    }
    if (-not $pyOk) {
        $missing.Add("MISSING python：找不到可用的 Python 3.10+（检查值：$pyForConfig）")
    }
    if (-not $hasGit) {
        $missing.Add('MISSING git：PATH 上找不到可用的 git')
    }
    if (-not $isGitRepo) {
        $missing.Add("MISSING repo_git：$Repo 不是有效的 git 仓库")
    }
    $delegateSkill = Join-Path $env:USERPROFILE '.claude\skills\oil-delegate'
    $delegateEntry = Join-Path $delegateSkill 'scripts\delegate.py'
    if (-not (Test-Path -LiteralPath $delegateEntry -PathType Leaf)) {
        $missing.Add("MISSING oil-delegate：找不到 $delegateSkill（缺少 scripts\delegate.py）")
    }
    $reviewSkill = Join-Path $env:USERPROFILE '.claude\skills\oil-code-review'
    $reviewStandard = Join-Path $reviewSkill 'references\standard.md'
    if (-not (Test-Path -LiteralPath $reviewStandard -PathType Leaf)) {
        $missing.Add("MISSING oil-code-review：找不到 $reviewSkill（缺少 references\standard.md）")
    }
    if (-not (Get-Command -Name 'agy' -ErrorAction SilentlyContinue)) {
        $missing.Add('MISSING agy：PATH 上找不到 agy')
    }
    if (-not (Get-Command -Name 'codex' -ErrorAction SilentlyContinue)) {
        $missing.Add('MISSING codex：PATH 上找不到 codex')
    }

    if ($missing.Count -gt 0) {
        foreach ($line in $missing) { $line }
    } else {
        'PREREQ_OK'
    }
} catch {
    "ERROR $($_.Exception.Message)"
    exit 2
}
exit 0
