# 工具

## `task.ps1` 的九个命令

在工具目录里运行：`pwsh -NoProfile -File <oil-crew>\scripts\task.ps1 <命令> -Task <任务号> [-Root <工具目录>] [参数]`。

- `-Root` 默认当前目录（也可用 `-Repo` 临时覆盖 `crew.json` 的仓库路径）。工具目录缺少 `crew.json` 时退出码 2，并说明缺什么。

| 命令 | 做什么 |
|---|---|
| `start` | 从配置的主分支建分支 `agent/<任务号>` 和工作树 `wt\<任务号>`，记下基线，把任务卡模板复制成 `card.md` |
| `prompt` | 用技能的 `templates\<模板>.md` 生成 `prompts\<名>.md`，自动填入占位符 |
| `run` | 经 `run-delegate.ps1` 调用开发（写模式）或审查（只读模式）；`-Resume` 续接 `state.json` 里同一执行器的会话；跑完自动 `check` |
| `dispatch` | 用 Orca 派发，代替 `run`：首次 `worker-start`（带上 `oil-delegate\config.json` 固定的 `--model`、`--effort`），`-Resume` 对同一执行器上一次的 dispatch 用 `send` 续接；dispatch id 和角色记进 `state.json` 的 `orca`，回执存 `logs\<名>.dispatch.json`。见 `orca.md` |
| `collect` | Orca 送来 `worker_done` 后运行：报告原文存进 `logs\<名>.md`；审查角色读结论、用只读模式 `check`，开发角色按任务卡范围 `check`；还没交回时打印 `COLLECT_PENDING` |
| `check` | 检查本轮的改动，见下 |
| `test` | 在工作树里跑 `crew.json` 配置的 `test_command`，输出进 `logs\<名>.log`，按退出码或 `SUITE` 行汇总打印一行结论和用时 |
| `snapshot` | `check` 通过后提交 `wip(<任务号>): <名>`；`-Force` 用于主控自己的改动，只查主分支、HEAD 和分支 |
| `squash` | 留下备份分支 `agent/<任务号>-wip`，把基线之后的提交压成一个，核对树不变，打印快进合并命令；不自己合并 |

- **角色：** `run`、`dispatch` 可加 `-Role dev|review`。dev 写、按任务卡范围检查；review 只读、要求最后一行是结论。不加时沿用 agy=dev、codex=review。同一任务里一个执行器只担一个角色，因为会话按执行器续接。
- **输出：** 每个命令只打印结论，细节写进 `logs\` 和 `checks\`。
- **退出码：** 0 通过；1 检查、运行或测试没过；2 用法或环境出错（包括缺少 `crew.json`）。
- **模板：** `prompt -Template` 用的是卡内的四个：开发 `dev`、返修 `fix`、审查 `review`、复审 `rereview`。`critique`、`arch-review` 由主控复制后手工填；`task-card` 由 `start` 复制成 `card.md`；`status` 是批次状态的起头。
- **提示词的占位符：** `RULES`（来自 `crew.json` 的 `rules` 字段，说明先读哪份规则文件，内可引用 `{{WT}}`）、`TASK`、`WT`、`BRANCH`、`BASE`、`HEAD`、`PREV`、`CARD` 自动填；`N`、`IDS`、`EXTRA`、`ITEMS` 分别来自 `-Round`、`-Ids`、`-Extra`、`-Items`。`-Extra` 收的是正文，传文件路径会把路径原样写进提示词；说明写在文件里时，用 `-Extra (Get-Content -Raw -Encoding utf8 <文件>).Trim()`。`-Items` 收的是文件路径，相对工具目录，要写成 `tasks\<卡>\<文件>`。给了 `-Extra` 而模板没有 `{{EXTRA}}` 时直接报错。提示词超过 30000 字会被拒绝，因为它要作为命令行参数传给 agy。

## 项目配置（`crew.json`）

放在工具目录根目录，由 `init.ps1` 生成或手工维护：

| 字段 | 必填 | 含义 |
|---|---|---|
| `schema_version` | 是 | 配置版本号（当前为 `1`） |
| `repo` | 是 | Git 仓库路径（`task.ps1 -Repo` 可覆盖） |
| `main_branch` | 否 | 主分支名（默认 `master`，如 `main`） |
| `python` | 是 | Python 解释器路径（供 `run-delegate.ps1`、`parse_run.py` 和命令中的 `{{PYTHON}}` 使用） |
| `test_command` | 是 | 测试命令（字符串，在工作树目录下通过 pwsh 执行；支持 `{{WT}}`、`{{PYTHON}}`、`{{REPO}}`、`{{ROOT}}`、`{{TASK}}`、`{{BRANCH}}`、`{{MAIN_BRANCH}}`）。按退出码判通过与否；若输出包含 `SUITE <名> ran=... failed=... skipped=... seconds=... OK\|FAILED` 行，则照旧汇总显示各套件耗时 |
| `rules` | 是 | 提示词里「先读哪份规则」的说明，填入模板的 `{{RULES}}`（可引用 `{{WT}}`） |
| `test_rules` | 否 | `check` 检查「不许删测试」的规则对象；省略或设为 `null` 时跳过该检查并在结论注明 `[跳过删测试检查：未配置 test_rules]` |
| `test_rules.file_pattern` | 配 `test_rules` 时必填 | 匹配测试文件相对路径（`/` 分隔）的正则，如 `(^\|/)tests/[^/]+\.py$` |
| `test_rules.name_pattern` | 配 `test_rules` 时必填 | 从测试文件行提取测试名的正则（优先取第 1 个非空捕获组），如 `^\s*def (test\w*)\s*\(` |
| `test_rules.assert_pattern` | 否 | 统计断言行数的正则，减少时只提示不拦；省略时不统计断言数 |

## 初始化（`init.ps1`）

```powershell
pwsh -NoProfile -File <oil-crew>\scripts\init.ps1 -Root <工具目录> -Repo <仓库> [-MainBranch <分支>] [-Python <路径>] [-TestCommand <命令>] [-Rules <规则说明>] [-TestFilePattern <正则>] [-TestNamePattern <正则>] [-AssertPattern <正则>] [-NoTestRules] [-DryRun]
```

- 创建工具目录及 `tasks\`、`wt\`、`oil-delegate\`，写入 `crew.json` 和 `oil-delegate\config.json`（固定 `enabled_runners`、`runner_models`、`runner_efforts`、`roles`）。
- 已有目录和文件不覆盖，重复运行只补缺项；`-DryRun` 只列出要建、要写的项，不写任何文件或目录。
- 检查本机前提（只检查，不安装，不改 `AGENTS.md`），每缺一项打印一行 `MISSING ...`：pwsh 7、Python 3.10+、git、仓库是 git 仓库、`~/.claude/skills/oil-delegate`、`agy`、`codex`。

## `check` 查什么

| 检查项 | 通用还是项目特有 |
|---|---|
| 主分支没动过 | 通用 |
| HEAD 在最近的快照上，分支没换 | 通用 |
| 改动都在任务卡 `allow` 代码块列出的文件里 | 通用 |
| 没删文件 | 通用 |
| 没删测试；断言变少只提示，不拦 | 通用。按 `crew.json` 的 `test_rules` 识别；未配置时跳过并在结论注明 |
| 改过的文本文件无 BOM；CRLF 只提示 | 通用 |
| `-ReadOnly`：什么都不许改，用于审查这类只读运行 | 通用 |

- 测试改了名、或者一个用例拆成几个，也会报"删了测试"。按下面的步骤核实：
  1. 把旧用例和新用例里的断言行各自排序；
  2. 用 `comm` 比，确认旧的一条不少；
  3. 用 `snapshot -Force` 提交；
  4. 在 `status.md` 里写明新旧用例名的对应关系。
- 主控每轮还要补查项目特有的卫生（写在项目的 `AGENTS.md` 里）。
- 审查提示词里写明"这些主控已经查过"，审查就能把时间花在需要判断的地方。

## 回退：没有 Orca 时用 `run`

Orca 不可用时，`task.ps1 run` 经 `run-delegate.ps1` 调 oil-delegate，一条命令做完派发、等待和检查；方案挑刺、架构审查这类卡流程外的只读运行，直接用 `run-delegate.ps1 -Mode read`，再用 `parse_run.py` 判结论。

### `run-delegate.ps1`：超时守护

oil-delegate 在 Windows 上超时后只杀它的直接子进程，所以外面加了一层守护（默认 60 分钟）。超时后：
1. 结束整棵进程树；
2. 再结束能确认属于本任务的残留进程，即路径或命令行里带着工作树路径的进程；
3. 认不出归属的进程不动，只列出来写进报告。

另外：
- oil-delegate 自己的超时比守护多 10 分钟，保证守护先触发。
- 启动前去掉 `HTTP_PROXY`、`HTTPS_PROXY`：Claude 桌面版会给子进程加上这两个变量，走那个代理时 agy 拉模型列表会超时。
- 长中文提示词逐个参数交给 .NET 转义，不经过 PowerShell 拼接。
- 传入 `-Root <工具目录>`（默认当前目录）：从 `<工具目录>\crew.json` 读 `python` 路径，并将 `--home` 设为 `<工具目录>\oil-delegate`。

### `parse_run.py`：一次运行的结论

从 `<工具目录>\oil-delegate\config.json`（可通过 `--config` 指定，默认当前目录下的 `oil-delegate\config.json`）读取 `runner_models`、`runner_efforts` 作为固定值，最后一行是结论，写进 `checks\<名>.run.txt`：

| 结论 | 含义 | 主控怎么办 |
|---|---|---|
| `RUN_OK` | 正常完成；执行器、模式、模型都和固定值一致 | 继续 |
| `GUARD_TIMEOUT` | 守护叫停了这次运行 | 停下，不重试 |
| `LAUNCH_FAILED` | 输出里没有结果 | `check` 显示没有改动时，才重试一次 |
| `RUN_FAILED` | CLI 报告失败 | 认证或额度出了问题就停下；启动时就失败、也没有改动的，重试一次 |
| `MODEL_MISMATCH` | 执行器、模式、模型或推理强度和固定值不一致 | 停下问用户，不默默换 |
| `CHECK_BY_HAND` | 输出读不出来；错误输出里有认证、额度、权限相关的字；续接后会话号对不上；审查最后一行不是 PASS 或 NEEDS_CHANGES | 主控自己看文件判断 |

- agy 启动时要先拉模型列表，网络慢时会超时，随后报"认不出模型"（`is not recognized as a known model`），其实模型名没错。这发生在开工之前，可以直接重试。

### 运行记录

oil-delegate 的 home 在工具目录的 `oil-delegate\`：`config.json` 固定执行器、角色和模型；每次运行在 `runs\<时间戳>\` 留下提示词、原始事件流、stderr、`output.md` 和 `result.json`，永不自动删除。结果以运行记录为准。

模型只固定在这个文件里，不改各个 CLI 的全局配置。
