# 工具

## `task.ps1` 的命令

在工具目录里运行：`pwsh -NoProfile -File <oil-crew>\scripts\task.ps1 <命令> -Task <任务号> [-Root <工具目录>] [参数]`。

- `-Root` 默认当前目录（也可用 `-Repo` 临时覆盖 `crew.json` 的仓库路径）。工具目录缺少 `crew.json` 时退出码 2，并说明缺什么。

| 命令 | 做什么 |
|---|---|
| `start` | 从配置的主分支建分支 `agent/<任务号>` 和工作树 `wt\<任务号>`，记下基线，把任务卡模板复制成 `card.md`，并在同工具目录其他任务中检查基线是否已有合格测试记录，输出 `BASE_TESTED <任务>/<名>` 或 `BASE_UNTESTED` |
| `prompt` | 用技能的 `templates\<模板>.md` 生成 `prompts\<名>.md`，自动填入占位符；`{{PREV}}` 改用最近一次有效审查（按派发时间，跳过缺少或无法解析 `started` 的记录）派发时的 `HEAD`，没有有效审查记录时才退回倒数第二个快照（或 `base`） |
| `run` | 经 `run-delegate.ps1` 调用开发（写模式）或审查（只读模式）；`-Resume` 续接 `state.json` 里 `sessions[执行器]`；审查时核对提示词含当前完整 `HEAD`（缺则报 `PROMPT_STALE`）；启动 delegate 前先在 `runs.<名>` 记下待收集记录（`runner`、`role`、`head`、`tree`、`started`、`collected_ok=false`），跑完自动 `check` 并写回 `ended`、`seconds`、`collected_ok`、`check` 与 `verdict` |
| `dispatch` | 用 Orca 开新会话，或用 `-Resume` / `-ResumeFrom <任务号>` 核对来源后续接。最终模型不能为空（缺固定配置且未传 `-Model`，或来源记录模型为空时拒绝），审查时核对提示词含当前完整 `HEAD`（缺则报 `PROMPT_STALE`），派发记进 `state.json` 的 `orca.runs.<名>`（含派发时的 `head` 与 `tree`），回执存 `logs\<名>.dispatch.json`。见 `orca.md` |
| `collect` | Orca 送来 `worker_done` 后运行，报告原文存进 `logs\<名>.md`（codex 审查遇到 transcript 与 `worker_done` 结论冲突时两份原文分别存进 `logs\<名>.transcript.md` 和 `logs\<名>.worker_done.md`、`collected_ok=false`；transcript 遇到 `source_changed` 自动从头重读一次，选中的最后一段被截断时改用 `worker_done`）。审查读结论并用只读模式 `check`，开发核对工作树并按任务卡范围 `check`。结果（`ended`、`seconds`、`outcome`、审查的 `verdict`、`check`、`collected_ok`）写回 `orca.runs[<名>]`。还没交回时打印 `COLLECT_PENDING`，不写回 |
| `check` | 检查本轮的改动，见下 |
| `accept` | 记下主控对最晚一次 `NEEDS_CHANGES` 审查的接受：`accept -Name <审查名> -Items <分诊文件>`；要求所有审查记录的 `started` 均可解析、派发代码树等于当前 `HEAD` 的树、已收集成功、分诊文件存在且在本任务目录内，写入接受时间与相对任务目录的分诊文件路径并输出 `ACCEPTED <审查名>`（不满足输出 `ACCEPT_REFUSED <原因>` 退出码 1） |
| `test` | 要求工作树干净且 `HEAD` 在最后快照上（否则拒绝且不写记录），先写入 `result="running"`（含进程号、启动时间、`commit`、`tree`、`command_hash`），在工作树里跑 `crew.json` 配置的 `test_command`，输出进 `logs\<名>.log`，按退出码或 `SUITE` 行汇总打印一行结论和用时，超过 `test_timeout_seconds` 则结束本次启动的整棵进程树并报 `TEST_TIMEOUT`，结束时复查工作树和 `HEAD`（有变化记 `clean=false` 与 `dirty_files`，不能用作门禁）并写回 `state.json` 的 `tests[<名>]` |
| `snapshot` | `check` 通过后提交 `wip(<任务号>): <名>`；`-Force` 用于主控自己的改动，门禁只查主分支、HEAD 和分支，测试改名照常记下 |
| `squash` | 校验提交说明格式（多行时第二行须为空行）与只读 `check` 后，核对合并门禁（当前代码树和 `command_hash` 上至少有一条干净通过的 `test` 记录，且所有审查记录的 `started` 均可解析、按派发时间最晚的 `review` 在当前代码树上收集成功且结论为 `PASS` 或已用 `accept` 接受；不满足则输出 `GATE_REFUSED <原因>` 退出码 1，不建 `-wip` 分支），放行先输出 `GATE_OK <审查名> PASS` 或 `GATE_OK <审查名> ACCEPTED <分诊文件>`，再留下备份分支 `agent/<任务号>-wip`，把基线之后的提交压成一个，核对树不变，打印快进合并命令；无绕过参数，不自己合并 |
| `status` | 只读打印卡摘要（base/head/squashed、主分支含未动/已动/已合并、工作树、未提交改动）、派发与测试明细（兼容老文件，每条测试标明 `运行中`/`未完成`/`通过`/`失败`/`超时`/`已过期`/`旧格式`）、一行 `门禁：可合并（依据）` 或 `门禁：不可合并（原因）`（附当前测试命令哈希前 12 位）及 `status.md`「各轮记录」草稿（含非 `succeeded` 的 `outcome`）；不调 Orca、不写文件 |

- `run`、`dispatch` 可加 `-Role dev|review`。默认 agy=dev、codex=review。`dispatch` 按 `orca.last[执行器]` 续接，`run` 按 `sessions[执行器]` 续接。同一卡应为开发、审查选不同执行器。
- `dispatch` 可加 `-Model <id>`、`-Effort <low|medium|high|xhigh|max>`、`-ResumeFrom <任务号>`。开新会话时，按次参数覆盖 `oil-delegate\config.json` 的固定值（固定强度转成小写再比较、记录），最终模型不能为空；`-Model` 须在当前执行器的 `models` 列表中登记，固定模型自动视为已登记。续接时 `-Model` 和 `-Effort` 只参与来源比对。`run` 等其他命令传这三个参数会报错。
- `orca.runs[<名>]` 总会记录 `model` 和 `effort`：`model` 一定有值（更早的旧记录里可能是空串），`effort` 没有固定值也没传时记空串，T16 起还会记派发时的 `head`、`tree`、`collect` 后的 `collected_ok`，以及 `accept` 接受时的 `accepted_at` 和 `accepted_items`。回退路径 `run` 的运行记录写进 `state.json` 的 `runs.<名>`，同样记 `runner`、`role`、`head`、`tree`、`started`、`ended`、`seconds`、`collected_ok`、`check`、审查 `verdict` 与 `accepted_at`/`accepted_items`，在 `accept`、`squash` 门禁与 `status` 中和 `orca.runs` 一视同仁。续接时沿用来源记录里的值，并用 `resumed_from` 记来源卡号。跨卡时用 `old_worktree` 记旧工作树，随后同卡续接时沿用该值。跨卡发出的正文存 `logs\<名>.sent.md`。
- **测试命令哈希与基线：** `command_hash` 对 `crew.json` 原始 `test_command` 与 `python` 字段（`{{PYTHON}}` 替换目标）按 UTF-8 算 SHA-256，不含 `test_command` 调用的外部或仓库外测试入口脚本。这类外部脚本修改后，下一张卡 `start` 时主控不认 `BASE_TESTED`，照样跑 `test -Name base`。
- **输出：** 除 `status` 外，每个命令只打印结论，细节写进 `logs\` 和 `checks\`。
- **测试超时：** 主控在后台跑 `test` 时，后台命令的时限要大于 `crew.json` 的 `test_timeout_seconds`（默认 `1200` 秒），避免外层提前中断；超时后仅结束本次 `test` 启动的整棵进程树，打印 `TEST_TIMEOUT wall=<秒>s（日志 <路径>）` 并退出码 1，`tests[<名>]` 记 `passed=false`、`result="timeout"`。`test` 正常结束时，测试命令留在后台的子孙进程也会被结束。
- **退出码：** 0 通过；1 检查、运行或测试没过；2 用法或环境出错（包括缺少 `crew.json`）。
- **状态锁与原子写入：** 写 `state.json` 时先独占打开同目录 `state.json.lock` 再读改写并原子替换（`status` 不加锁）；环境变量 `OIL_CREW_LOCK_WAIT_MS` 可设等锁超时上限（默认 `10000` 毫秒，只用于测试缩短等待）。
- **模板：** `prompt -Template` 用的是卡内的四个：开发 `dev`、返修 `fix`、审查 `review`、复审 `rereview`。`oil-plan\templates\critique.md`、`oil-code-review\templates\arch-review.md` 由主控复制后手工填；`task-card` 由 `start` 复制成 `card.md`；`status` 是批次状态的起头。
- **提示词的占位符：** `RULES`（来自 `crew.json` 的 `rules` 字段，说明先读哪份规则文件，内可引用 `{{WT}}`）、`TASK`、`WT`、`BRANCH`、`BASE`、`HEAD`、`PREV`、`CARD`、`STANDARD_REVIEW`、`STANDARD_REREVIEW`（只给 `review`、`rereview` 用：把兄弟技能 `oil-code-review\references\standard.md` 的「首审」「复审」一节原文内联，找不到文件或这一节时报错、不写提示词）、`RENAMED_TESTS`（`review` 从 base 起、`rereview` 从 `{{PREV}}` 之后到当前快照为止各快照记下的 `TEST_RENAMED` 行，没有时整段不出现）自动填；`N`、`IDS`、`EXTRA`、`ITEMS` 分别来自 `-Round`、`-Ids`、`-Extra`、`-Items`。`-Extra` 收的是正文，传文件路径会把路径原样写进提示词；说明写在文件里时，用 `-Extra (Get-Content -Raw -Encoding utf8 <文件>).Trim()`。`-Items` 收的是文件路径，相对工具目录，要写成 `tasks\<卡>\<文件>`。给了 `-Extra` 而模板没有 `{{EXTRA}}` 时直接报错。提示词超过 30000 字会被拒绝，因为它要作为命令行参数传给 agy。

| 结论或问题 | 含义 |
|---|---|
| `RESUME_REFUSED` | 续接记录或字段缺失、角色/模型/强度不同，或尝试跨卡续接审查会话。脚本在调用 Orca 和写状态前退出 |
| `WRONG_GIT_ROOT` | 开发报告首个非空行里的 Git 根目录和本卡工作树不同，按斜杠统一、忽略大小写和末尾斜杠后比对。跨卡派发当轮的报告缺路径时只提示 |
| `OLD_WORKTREE_CHANGED` | `old_worktree` 记录的旧工作树仍存在，且 `git status --porcelain` 报告有改动。旧目录还在但已无法确认为工作树根目录时只提示 |
| `STATE_LOCK_TIMEOUT` | 等 `state.json.lock` 超时，`state.json` 保持原样并退出（退出码 2） |
| `STATE_WRITE_FAILED` | `snapshot` / `squash` 已提交或 `dispatch` 已派出 worker 后写 `state.json` 失败（等锁超时或替换重试用完），不回滚外部操作。恢复：先确认这张卡没有别的命令在跑，再按这一行给出的提交号或 dispatch id 手工补 `state.json` 里对应的字段（`snapshot` 补 `head` 和 `snapshots`，`dispatch` 补 `orca.runs.<名>` 和 `orca.last`，其中除 dispatch id 外的 `runner`、`role`、`run`、`head`、`tree`、`model`、`effort`、`started` 以及续接时的 `resumed_from`、`old_worktree` 从回执 `logs\<名>.dispatch.json`、当时 `HEAD`/`HEAD^{tree}` 与派发参数补，`squash` 补 `head` 和 `squashed`）；不要重跑 `snapshot`/`dispatch`/`squash` 原命令，换个名字重派会多派一个 worker。另：`collect` 存好报告后若写状态失败（`STATE_LOCK_TIMEOUT` 或 `ERROR`），`status` 会把它当成已收集，但状态里没有 `outcome` 和检查结果；故障解除后用同一个 `-Name` 重跑 `collect` 即可（`collect` 允许同名重跑，会覆盖报告并补写状态） |
| `TEST_TIMEOUT` | `test` 超过 `crew.json` 的 `test_timeout_seconds`，仅结束本次启动的整棵进程树，`tests[<名>]` 记 `passed=false`、`result="timeout"`，退出码 1 |
| `BASE_TESTED` / `BASE_UNTESTED` | `start` 在同工具目录其他任务里查找基线代码树与当前测试命令哈希均匹配的干净通过记录；找到则输出 `BASE_TESTED <任务>/<名>`，找不到输出 `BASE_UNTESTED` |
| `PROMPT_STALE` | 角色为 `review` 去 `dispatch` 或 `run` 时（含 `-Resume`），提示词正文里缺少当前 `HEAD` 完整提交号；不派发、不写记录并退出码 1 |
| `GATE_REFUSED` | `squash` 合并门禁未通过（缺当前代码树和命令哈希上干净通过的 `test`，存在缺少或无法解析 `started` 的审查记录，或最晚派发的 `review` 未收集成功/不是当前树/结论既非 `PASS` 也未被 `accept` 接受；旧格式记录提示重跑 `test`，审查记录缺/坏 `started` 时在 `state.json` 补上 `started` 再重跑）；不建 `-wip` 分支并退出码 1 |
| `GATE_OK` | `squash` 合并门禁放行时在 `SQUASHED` 前输出：`GATE_OK <审查名> PASS` 或 `GATE_OK <审查名> ACCEPTED <分诊文件>` |
| `ACCEPTED` / `ACCEPT_REFUSED` | `accept -Name <审查名> -Items <分诊文件>` 核对所有审查记录均含可解析 `started`、最晚审查、`HEAD` 代码树、收集成功、`NEEDS_CHANGES` 与任务目录内分诊文件存在；通过写接受时间与相对路径并输出 `ACCEPTED <审查名>`，不满足输出 `ACCEPT_REFUSED <原因>` 不写记录并退出码 1（若因审查记录缺或无法解析 `started` 被拒，在 `state.json` 补上 `started` 再重跑） |
| `REVIEW_VERDICT_CONFLICT` | codex 审查的 transcript 最后一段与 `worker_done` 正文各有合法结论且相互冲突；两份原文存进 `logs\<名>.transcript.md` 和 `logs\<名>.worker_done.md` 并输出路径与两边结论，`collected_ok=false`、清除旧 `verdict` 并退出码 1（恢复见 `orca.md`） |

## 项目配置（`crew.json`）

放在工具目录根目录，由 `init.ps1` 生成或手工维护：

| 字段 | 必填 | 含义 |
|---|---|---|
| `schema_version` | 是 | 配置版本号（当前为 `1`） |
| `repo` | 是 | Git 仓库路径（`task.ps1 -Repo` 可覆盖） |
| `main_branch` | 否 | 主分支名（默认 `master`，如 `main`） |
| `python` | 是 | Python 解释器路径（供 `run-delegate.ps1`、`parse_run.py` 和命令中的 `{{PYTHON}}` 使用） |
| `test_command` | 是 | 测试命令（字符串，在工作树目录下通过 pwsh 执行；支持 `{{WT}}`、`{{PYTHON}}`、`{{REPO}}`、`{{ROOT}}`、`{{TASK}}`、`{{BRANCH}}`、`{{MAIN_BRANCH}}`）。按退出码判通过与否；若输出包含 `SUITE <名> ran=... failed=... skipped=... seconds=... OK\|FAILED` 行，则照旧汇总显示各套件耗时；`state.json` 的 `tests.<名>` 记 `passed`、`result`（`running`/`passed`/`failed`/`timeout`）、`commit`、`tree`、`command_hash`、`pid`、`pid_started`、`started`、`ended`、`clean` 与 `dirty_files` |
| `test_timeout_seconds` | 否 | 测试超时秒数（正整数，默认 `1200`；填 `0`、负数或非整数报错退出）。主控在后台跑 `test` 时，后台命令的时限要大于 `test_timeout_seconds` |
| `rules` | 是 | 提示词里「先读哪份规则」的说明，填入模板的 `{{RULES}}`（可引用 `{{WT}}`） |
| `models` | 否 | 按执行器登记可用的模型 ID，如 `{"agy": ["gemini-4-neon-xhigh"], "codex": ["gpt-6.2-sol"]}` |
| `test_rules` | 否 | `check` 检查「不许删测试」的规则对象；省略或设为 `null` 时跳过该检查并在结论注明 `[跳过删测试检查：未配置 test_rules]` |
| `test_rules.file_pattern` | 配 `test_rules` 时必填 | 匹配测试文件相对路径（`/` 分隔）的正则，如 `(^\|/)tests/[^/]+\.py$` |
| `test_rules.name_pattern` | 配 `test_rules` 时必填 | 从测试文件行提取测试名的正则（优先取第 1 个非空捕获组），如 `^\s*def (test\w*)\s*\(` |
| `test_rules.assert_pattern` | 否 | 匹配断言行的正则（选行时不区分大小写，去首尾空白后按区分大小写的多重集比对）：测试名减少且旧版有匹配断言并都在时记 `TEST_RENAMED` 只提示不拦，少了旧断言或旧版没有任何匹配 `assert_pattern` 的断言行时判 `TEST_REMOVED`；测试名都在但少了旧断言时只提示不拦；省略时认不出改名，少测试名一律判 `TEST_REMOVED` |
| `test_rules.skip_pattern` | 否 | 覆盖内置的跳过测试行正则（内置覆盖 unittest、pytest、Vitest/Jest 常见跳过写法）；新增跳过行时判 `TEST_SKIPPED` 失败 |

## 初始化（`init.ps1`）

```powershell
pwsh -NoProfile -File <oil-crew>\scripts\init.ps1 -Root <工具目录> -Repo <仓库> [-MainBranch <分支>] [-Python <路径>] [-TestCommand <命令>] [-Rules <规则说明>] [-TestFilePattern <正则>] [-TestNamePattern <正则>] [-AssertPattern <正则>] [-NoTestRules] [-DryRun]
```

- 创建工具目录及 `tasks\`、`wt\`、`oil-delegate\`，写入 `crew.json` 和 `oil-delegate\config.json`（固定 `enabled_runners`、`runner_models`、`runner_efforts`、`roles`）。
- 已有目录和文件不覆盖，重复运行只补缺项；`-DryRun` 只列出要建、要写的项，不写任何文件或目录。
- 检查本机前提（只检查，不安装，不改 `AGENTS.md`），每缺一项打印一行 `MISSING ...`：pwsh 7、Python 3.10+、git、仓库是 git 仓库、`~/.claude/skills/oil-delegate`、`~/.claude/skills/oil-code-review`（`prompt` 要读它的 `references\standard.md`）、`agy`、`codex`。

## `check` 查什么

| 检查项 | 通用还是项目特有 |
|---|---|
| 主分支没动过 | 通用 |
| HEAD 在最近的快照上，分支没换 | 通用 |
| 改动都在任务卡 `allow` 代码块列出的文件里 | 通用 |
| 没删文件 | 通用 |
| 没删测试、没新增跳过；改名且文件内旧断言都在只提示（`TEST_RENAMED`），只改或少了旧断言只提示 | 通用。按 `crew.json` 的 `test_rules` 识别（含 `assert_pattern` 多重集比对、内置或 `skip_pattern` 跳过检查）；未配置时跳过并在结论注明 |
| 改过的文本文件无 BOM；CRLF 只提示 | 通用 |
| `-ReadOnly`：什么都不许改，用于审查这类只读运行 | 通用 |

- 只有 `TEST_REMOVED`、`TEST_SKIPPED` 才需要主控核实，核实后用 `snapshot -Force` 提交。改名按文件内断言行多重集比对，不解析函数体：只有旧断言行确实消失时（如断言挪进辅助函数且文件内无同文旧断言）才会报 `TEST_REMOVED`；若同文件另有匹配 `assert_pattern` 的旧断言都在，删掉无断言用例也会记成 `TEST_RENAMED`，交审查逐个核对。
- 主控每轮还要补查项目特有的卫生（写在项目的 `AGENTS.md` 里）。
- 审查提示词里写明"这些主控已经查过"，审查就能把时间花在需要判断的地方。

## 回退：没有 Orca 时用 `run`

Orca 不可用时，`task.ps1 run` 经 `run-delegate.ps1` 调 oil-delegate，一条命令做完派发、等待和检查；方案挑刺、架构审查这类卡流程外的只读运行，直接用 `run-delegate.ps1 -Mode read`，再用 `parse_run.py` 判结论。

### `run-delegate.ps1`：超时守护

oil-delegate 在 Windows 上超时后只杀它的直接子进程，所以外面加了一层守护（默认 60 分钟）。超时后：
1. 只结束本次自己启动的那棵进程树（通过作业对象与核对创建时间，不动无关进程）；
2. 同工作树路径下按路径匹配到或其他认不出归属的运行中进程不动，只列为 `not_killed` 写进输出（不再输出 `killed_leftover`）。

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
