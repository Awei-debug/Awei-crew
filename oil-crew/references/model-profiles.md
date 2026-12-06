# 模型能力画像

要选模型时才读。规则（硬约束、怎么选、什么时候换、谁拍板）在 `agents.md`，这里只放运行配置、证据和初始推荐。

画像回答「适不适合」，不回答「能不能用」：没通过 `agents.md` 的接入实测、当前执行器调不到的模型，不参与派发。

## 证据怎么用

1. **自身执行记录**（本文末尾）：最贴近真实工程，但样本少时只算初步证据。
2. **外部公开评测**：建立初始认知，尤其是没用过的新模型。
3. **主控的一般认知**：前两者都没有时才用，在任务卡的原因里写明。

- 同等相关时自身记录优先；和外部评测冲突时，以自身记录为准并记下冲突。
- 只比较同档位的数据。异档位的只作专项能力的旁证，不当成实际运行配置的成绩。
- 不算加权总分，不排综合名次，不写评分程序。
- 外部数据只在三种时候补：首次建画像、引入新模型、实际用的模型有重要版本变化。不定期追排行榜。

## 实际运行配置（2026-12-06）

| 执行器 | 厂商 | 模型 | 推理强度 | 固定在 |
|---|---|---|---|---|
| Claude Code（主控） | Anthropic | Claude Opus 5.5 | xhigh | Claude Code 设置 |
| codex（codex-cli 0.174.0） | OpenAI | GPT-6.2 Sol | xhigh | 项目 `oil-delegate\config.json`：`runner_models.codex = gpt-6.2-sol`，`runner_efforts.codex = xhigh` |
| agy（1.5.25） | Google | Gemini 4 Hydrogen | xhigh | `runner_models.antigravity = gemini-4-hydrogen-xhigh`（强度写在模型名里） |
| agy | Google | Gemini 4 Neon | xhigh | `runner_models.antigravity = gemini-4-neon-xhigh` |

Opus、Sol 不用 max，用户明确同意才升。

## 初始推荐（柔性，不绑定角色）

| 模型 | 优先考虑 | 依据 |
|---|---|---|
| Opus 5.5 | 主控编排、方案设计、视觉和交互规划 | 同档位 AA、Terminal-Bench 居中偏上；WebDev 前端领先（max 档，旁证） |
| Sol 6.2 | 高效率工程实现、算法、缺陷修复、独立代码审查 | FrontierCode 输出 token 约为其余三家的 1/6–1/3；审查准确率 91.6%（high 档，旁证）；Terminal-Bench-Science 66.7% |
| Neon | 复杂工程实现、长上下文理解、多模态、复杂审查 | 同档位 AA、Terminal-Bench、FrontierCode、HLE 均最高（FrontierCode 和 Opus 基本持平）；GraphWalks 256k–1M BFS F1 95.2%（官方，未标档位） |
| Hydrogen | 常规实现、边界清楚的独立子任务、数据自动化、专项检查 | AutomationBench 76.1% 第二；其余同档位评测最低或并列最低；FrontierCode 输出 token 最多 |

**证据不足，待验证：** Vue / TypeScript 工程、Python 后端、GIS 算法、任务拆解、架构可维护性审查。没有四个模型都覆盖的可比评测，不排名，靠自身记录补。

## 外部评测

采集日期 2026-12-06，子 Agent 逐项对过原页面。

### 同档位：四家都是 xhigh

| 评测 | Opus 5.5 | Sol 6.2 | Hydrogen | Neon | 环境和出处 |
|---|---:|---:|---:|---:|---|
| AA Intelligence Index | 58 | 56 | 54 | 62 | AA 对比页① |
| Terminal-Bench 4.1 | 59.6% | 55.1% | 55.1% | 65.2% | AA 统一环境① |
| FrontierCode 2.0 | 44.2% | 42.8% | 39.0% | 44.4% | AA 统一环境① |
| FrontierCode 2.0（原生 CLI） | 44.7% | 39.8% | 38.9% | 44.8% | Claude Code / Codex / Antigravity CLI / Antigravity CLI② |
| Terminal-Bench-Science 0.1 | 61.9% | 66.7% | 49.5% | 70.0% | AA 统一环境① |
| HLE-Diamond | 64.0% | 61.8% | 58.8% | 71.3% | AA① |
| AutomationBench-AA | 65.0% | 70.6% | 76.1% | 79.3% | AA① |
| FrontierCode 原生 CLI 平均输出 token | 88,053 | 26,387 | 153,739 | 127,992 | 同②，只说明这个评测环境，不推算订阅额度 |

- ① AA 对比页的标题数字是 max 档（Opus 59、Sol 57），上表取的是 xhigh 行。Opus、Sol 的行和档位对应是抓取时按顺序认的，【待核验】：用前在浏览器里看一眼。
- ② xhigh 行出自 benchmarkalmanac。cognition 官方页只列 Opus、Sol 的 max 和 Neon 的 high，只有 Hydrogen 的 xhigh（38.9%）能在官方页对上。

### 异档位：只作专项旁证

| 评测 | Opus 5.5 | Sol 6.2 | Hydrogen | Neon | 出处 |
|---|---|---|---|---|---|
| WebDev Arena 综合（2026-12-04 榜） | 1818（max） | 1752（max） | 1701（xhigh） | 1759（xhigh） | arena.ai③ |
| WebDev Arena Frontend | 1863（max） | 1778（max） | 1726（xhigh） | 1789（xhigh） | arena.ai③ |
| 代码审查 得分 / 召回 / 准确 | 78.9 / 75.0% / 83.2%（xhigh） | 81.7 / 73.8% / 91.6%（high） | 77.4 / 69.9% / 86.7%（high） | 80.2 / 75.2% / 86.0%（high） | prasso④ |

### 出处

- ① https://artificialanalysis.ai/models/comparisons/gpt-6-2-sol-vs-claude-opus-5-5 ；https://artificialanalysis.ai/models/comparisons/gemini-4-neon-vs-gemini-4-hydrogen
- ② https://www.benchmarkalmanac.com/benchmarks/frontiercode-2-0/?pool=all ；对照 https://cognition.com/frontiercode
- ③ https://arena.ai/leaderboard/code/webdev ；https://arena.ai/leaderboard/code/webdev/frontend
- ④ https://prasso.ai/benchmark
- GraphWalks：https://deepmind.google/models/model-cards/gemini-4-neon/

## 自身执行记录

每条写：日期、项目和卡、执行器 / 模型 / 强度、角色、发生了什么、说明了什么。只记会影响下次选人的事，跑完里程碑时从报告里补。

| 日期 | 项目 / 卡 | 执行器 / 模型 / 强度 | 角色 | 发生了什么 | 说明了什么 |
|---|---|---|---|---|---|
| 不详 | 早期任务 | codex / 不详 | 审查 | 抓到两处违反约定：旧命令行参数被改了行为、产品程序读了测试专用的环境变量，相关测试全绿 | 跨厂商审查能补测试的盲区 |
| 2026-12-04 | Campus Map Lab T08 | agy / gemini-4-neon-xhigh | 审查 | `worker_done` 只交摘要，`collect` 报 `REVIEW_VERDICT_MISSING`，完整报告要从终端翻 | agy 没有 transcript；模板已改为要求正文写完整报告 |
| 2026-12-05 | Campus Map Lab B1-2、B1-3 | codex / gpt-6.2-sol / xhigh | 开发 | 跨卡续接后改动都落在新工作树 | 续接开发可靠（样本 2） |
| 2026-12-05～06 | Campus Map Lab B3-1～B3-4（前端查空教室，照冻结原型实现） | codex / gpt-6.2-sol / xhigh | 开发 | 四张卡续接同一个会话，改动都落在新工作树，旧工作树没动过。首轮开发 405–1351 秒，返修 110–521 秒。三张卡首审 PASS。最大的 B3-2（25 个文件）漏搬一条样式，还漏了原型里写明的 3 个交互，返修 2 轮。B3-3 自选了比分诊更窄的修法：加一个选项，只在新功能里打开，旧调用方不动，审查认可。汇报会如实报出自己碰到的超时 | 有冻结原型时，前端实现可靠；大卡要在提示词里点名关键交互；跨卡续接可靠（样本累计 5）。修法有自己的判断，不机械照分诊 |
| 2026-12-05～06 | Campus Map Lab B3-0～B3-4 | agy / gemini-4-neon-xhigh | 审查 | 五张卡的首审和复审，每次审查后工作树都没有改动。首审 890–1408 秒，复审 126–251 秒。发现大多是「和原型对不齐」，都能指到原型行号；主控回读的都成立，没有因误报驳回的 | 有明确基准（原型、契约）时审查准、证据到行号；只读纪律可靠（样本约 10 次） |
| 2026-12-06 | Campus Map Lab B0–B2 后端、B3 前端的里程碑架构审查 | agy / gemini-4-neon-xhigh | 架构审查 | B0–B2 那次的 A1（补校区 ID）、A6（平面图按名称关联）都被采纳。B3 那次交了 8 条架构、6 条测试，每条带行号。主控回读的两条都成立，其中一个真实缺陷，四次逐卡审查都漏掉了，还有一条死断言。用补充消息追加「测试审查」也照做了。没改文件 | 适合整个子系统的只读审查，能看出跨卡累积的问题（样本 2）。性能收益这类数字是它推断的，要当推断用 |
| 2026-12-06 | Campus Map Lab B3 楼层平面图 | agy / gemini-4-hydrogen-xhigh | 开发（数据） | 照原图把楼层平面图描成 SVG。A座3楼先试点，其余 16 层分 5 路并行。17 层全部通过主控的结构校验，负责人叠加原图核对通过。碰到边界会主动提问，统一口径后照做。自查时留下 `__pycache__`，要主控清 | 边界清楚、能机器校验的并行数据任务，交给 Hydrogen 合适（样本 1）；要求它自查后清理临时文件 |
| 2026-12-05～06 | Campus Map Lab B3 设计原型 | Orca claude worker / Opus 5.5 | 设计 | 在仓库外做出可运行的单文件原型，负责人验收后返修一轮就冻结。之后它成了 B3 各卡的审查基准，审查发现大多能指到原型的行号 | 视觉和交互设计交给 Opus 合适（样本 1）。原型管不到仓库既有代码的交界和 jsdom 测不出的布局 |
