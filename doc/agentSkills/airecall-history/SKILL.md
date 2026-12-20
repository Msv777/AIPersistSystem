---
name: airecall-history
description: 当用户提到"上次对话""之前那个会话""我之前问过""那次让你改过的""当时的需求/原始问题/原文"等历史回溯意图时使用。已归档历史从 02_storage 的本机 SQLite FTS5（airecall.py）按三档查询并展开原文。
---

# AIrecall History 

检索用 `03_retrieval/AIrecall/airecall.py`。它直接查 `02_storage/sessions/**/*.jsonl` 建出来的本机 SQLite 索引，没有后台服务、没有 messages/activity 的 scope 拆分——正文、工具调用、工具返回、思考、标题都在同一张表里，一次查询就够。三档顺序和关键词挑法与旧 skill 第 2 节一致。不要启动自定义 subagent。

长上下文或者多路并行查询时,需要使用单个或者多个便宜价格的子代理来进行查询,但若对话刚开始或者查询内容较简单,可以自行查询.

多路并行查询也默认使用现有索引。只有符合第 0.1 节的按需更新条件时，才由主代理先执行一次不带 `--rebuild` 的 `build`，完成后再启动子代理。子代理只查询，不要各自 `build`。

脚本（在仓库根目录执行）：

```text
<REPO_ROOT>\03_retrieval\AIrecall\airecall.py
```

## 0. 约束

1. 默认使用现有索引，只读查询，不例行更新索引。只有有理由怀疑本次需要的记录超出现有索引覆盖范围时，才按第 0.1 节核对并按需增量更新。查询前检查外层是否最新；查询另一台机器的记录时，再检查第 02 层同步状态。不要主动 `build --rebuild`，也不要让多路子代理同时 `build`。
2. PowerShell 用 `python -u "<脚本>" ...`，参数用引号包住。不要用 `>` 重定向（UTF-16）。
3. 索引里的正文不截断，`search` 的 `snippet` 已经是完整片段；需要更大上下文时用 `context`，它直接重读归档原文件，拿到的是未截断原文。
4. 分支（`isSidechain`/`cursorBranch`，即被编辑覆盖的旧版本或 fork 来的历史）默认也在搜索范围内，命中会标 `[branch]`；不要因为看到 `[branch]` 就当成噪音丢弃——有真实案例显示分支里的信息主线完全没有。只有明确要排除时才加 `--main-only`。
5. 索引没有未发送草稿。不要把别的库里的草稿当成用户说过的话。

## 0.1. 查询前：仓库状态、同步与索引提示

### 查询前检查外层是否有未拉取的更新

这里的“非最新”仅指本地分支单纯落后于远端，有尚未拉取的更新：`ahead=0` 且 `behind>0`。本地有未提交修改、领先于远端、与远端有冲突或分叉，都不能单独判为“非最新”；分叉时即使 `behind>0`，也不触发这项终止条件。

每次独立召回任务开始、执行查询命令前，按上述定义检查外层是否有未拉取的更新。同一任务内换关键词无需重复检查。按实际分支和远端配置检查，并用本次远端查询（例如 `git ls-remote`）核实；不要只凭可能过期的 `origin/main`、本地与远端 SHA 不同或工作区状态判断“非最新”。

只有确认外层单纯落后、有未拉取的远端更新时，才因“非最新”终止本次召回，先要求用户更新 AIrecall 系统。用户明确提到跳过时，才可跳过这一项并继续。该例外及上述“最新”定义仅适用于外层检查；第 02 层冲突仍须终止。

> AIrecall 已终止：外层代码仓库有尚未拉取的远端更新。请先更新 AIrecall 系统，再进行历史查询；如需跳过此次外层检查，请明确说明。

### 查询另一台机器的记录时检查第 02 层同步状态

只有查询目标涉及另一台机器时，才例行检查 `02_storage` 的同步状态。按实际使用的方式，检查 Git 的本地 / 远端提交差异与冲突，或其它同步软件的同步进度、最近成功状态及冲突提示。Git 检查示例：

```powershell
$root = "<REPO_ROOT>"

git -C "$root\02_storage" status --short --branch
git -C "$root\02_storage" diff --name-only --diff-filter=U
```

Git 的远端状态还需实时核实；外层 gitlink 或旧远端跟踪分支不能证明第 02 层已同步。无法核实 Git 或其它同步软件的状态时，如实说明“同步状态未验证”，不要声称另一台机器的记录已齐全。普通未提交修改、本地领先或单纯的 gitlink 差异不等于冲突。

若发现第 02 层存在 Git 未解决冲突、未完成的 merge / rebase，或其它同步软件报告冲突，立即终止本次召回，先要求用户更新 AIrecall 系统。停止 `build`、`search`、`context` 和 `list-conv`，报告具体冲突；不要在召回任务中自行解决冲突。

> AIrecall 已终止：第 02 层存在同步冲突（列出文件或同步软件报告）。请先更新 AIrecall 系统，处理第 02 层冲突后再进行历史查询。

若所需的另一台机器记录尚未同步，提示先完成对应同步，不要据此认定记录不存在：

- **仅拉取 Git 远端归档**：无冲突且可快进时，可用 `git -C "$root\02_storage" pull --ff-only`。
- **Git 双向同步**：`<REPO_ROOT>\02_storage\Sync.bat` 会提交本机更改、`pull --rebase` 并推送；不执行采集或索引更新。
- **其它同步软件**：按实际软件完成同步，再核实所需机器的归档是否已到本机。

上述为同步提示；已有用户授权时再执行对应操作。完成同步后，仍按下面的查询范围条件决定是否更新索引。

### 仅在查询范围可能超出现有索引时更新

默认不检查索引新鲜度、不更新索引。只有有理由怀疑本次需要的记录尚未被当前索引覆盖时，才核对与目标有关的归档及索引范围，并按需更新。例如：需要刚采集的记录、另一台机器刚同步来的记录，或所查时间明显晚于已知索引覆盖时间。索引不存在时也无法覆盖目标记录，需要建立索引。

仅有零命中时，先按第 2 节调整查询；零命中本身不足以证明索引过期。是否并行查询、是否发生过采集或同步，也不单独构成更新理由。

确有上述需要且已通过前面的检查（或用户明确跳过外层检查）时，才执行一次增量更新，或向手动操作的用户提供以下命令：

```powershell
python -u "<REPO_ROOT>\03_retrieval\AIrecall\airecall.py" build
```

不加 `--rebuild`。该命令只刷新本机索引，不负责采集或同步。更新完成后再查询；更新失败则报告原因，不把旧索引的零命中当成“历史不存在”。

## 1. 命中种类（排序即优先级，已内置在 search 的输出顺序里）

不用像旧方案那样拆两次查询。一次 `search` 的结果已经按下面顺序排好：

| 顺序 | kind |
|---|---|
| 0 | 会话标题（`kind=title`，整条会话命中标题词时最先出现） |
| 1 | user/text（用户原话） |
| 2 | assistant/text（助手回复正文） |
| 3 | tool/command（工具调用、工具返回，含 `[ERROR]`/`[status]`/`[userDecision]` 标注） |
| 4 | think（思考过程） |

同一优先级内，主线排在分支（`[branch]`）之前，再按时间倒序。

## 2. 三档渐进查询

```text
用户要回溯
    │
    是否已有 session 和 seq？
    │ Yes                         │ 没有
    ▼                             ▼
L1：context                  挑 1–4 个独特词
--session --seq              优先 PascalCase / snake_case 标识符
--window 8                   少用「修改」「添加」这类常见动词
                             中文对不上时不要拆得更短
                             改英文标题词（见「排名噪声」）
                                  │
                                  ▼
                             L2：search 关键词 --limit 15
                             先不要加 --project
                             0 命中 → 多词自动退化成 OR（脚本内置），
                             仍是 0 → 换成更短/更独特的词，或单词分别查
                             有命中但前排几乎都是同一个常见词
                             （见下一节「排名噪声」）→ 丢掉该词再搜一轮
                             中文主题改用英文标题词
                             两三轮仍 0 或仍是同一批噪声
                             → L3：只用一个最独特的主题词
                             命中太多才加 --project 收窄
                                  │
                                  ▼
                             已有命中，但 Git / 磁盘 / 补丁还空
                             从命中抽出路径、文件名，再做一轮 search
                             对应旧 skill 的「再 query」。只加这一轮
                                  │
                                  ▼
                             优先对 role=user / role=assistant 的命中做 context
                             tool/command 命中的 snippet 本身就是证据，要读
                             不要只展开正文就停
```

### 排名噪声

结果第一行是 `op: OR (fallback)`，或前 15 条几乎都只含其中一个很常见的词（`Log`、`file`、`error`、`修改`），不含更独特的那个词：这一页不算命中。不要展开这些行，也不要据此写「没有这条会话」。

按这个顺序再搜一轮，最多两轮：

1. 丢掉高频词，只留更独特的词。
2. 主题是中文、会话标题往往是英文时，改搜英文标题词。标题是 `kind=title`，命中会排在最前。`配置日志` 被 `Log` 占满时，改搜 `lighting`（或 `Logging lighting`），不要继续堆 `ConfigSync`、`Debug.Log` 这类同样常见的词。
3. 连写中文会被收成一个 token。`导出当前配置数据` 里没有独立的 `灯光`，搜 `灯光` 或 `当前灯光` 对不上这一行。不要靠把中文短语拆得更短来补。

两三轮之后仍是同一批噪声，就进入 L3（一个最独特的主题词）或停。不要无限换近义词。

`--project` 只是收窄，不是必填。工程搬过盘、改过 Cursor 工作区名时，后期会话会落在另一个 project 文件夹里（例如插件目录还叫 `DemoPlugin`，工作区已经是 `DemoWorkspace`）。先不加 `--project` 搜一轮；只有命中太多才加上。若「最后维护日期」停在搬家之前，去掉 `--project` 再搜一次，或改用后来的工作区名。时间范围用 `--since`/`--until`（ISO 日期，如 `2026-01-01`），不要拿日期当唯一关键词。

## 3. 命令

```powershell
$py = "<REPO_ROOT>\03_retrieval\AIrecall\airecall.py"

# L2：一次查询覆盖正文 + 工具 + 思考 + 标题
python -u $py search "DemoPlugin" --limit 15

# 多个关键词（AND，自动 OR 回退）。工程没搬过家再加 --project
python -u $py search "asmdef" "编译" --limit 15

# 按时间范围收窄
python -u $py search "关键词" --since 2026-01-01 --until 2026-03-01

# L1 / 命中后展开。窗口 ±8，读的是归档原文，不截断
python -u $py context --session "<session>" --seq <seq> --window 8

# 不知道具体会话、只想按标题/工程找会话列表时
python -u $py list-conv --keyword DemoPlugin --limit 30

# 默认不执行；仅按第 0.1 节确认本次需要的记录可能超出现有索引时使用
python -u $py build
```

多词放同一个查询里，脚本会先 AND 再在 0 命中时自动 OR 回退。看到 `op: OR (fallback)` 时按上一节「排名噪声」处理，不要把这一页当成 AND 命中。

## 4. 命中字段

`search` 默认打印 Markdown，每条包含 `role/kind`（带 `[branch]` 标记时为分支）、`session`、`seq`、时间、`title`、`project (source/machine)`、`snippet`，以及对应的 `context` 命令。加 `--format json` 拿结构化字段：`session, file, seq, role, kind, ts, when, branch, snippet, title, project, source, machine`。

`context` 打印该 `session` 在 `seq ± window` 内的完整原始 JSONL 行（未截断），包含工具调用、工具返回、分支标记、元数据行（标题/改动文件/摘要/待办，`type=system` 的第一行）。

## 5. 停

每一轮关键词先 AND 后自动 OR。`op: OR (fallback)` 且前排只剩常见词时，按「排名噪声」丢掉该词或改英文标题词，这一轮不算结束。从真正命中里得到新的路径或文件名后，最多再做一轮 `search`。展开 user/assistant 命中，最多 8 个窗口。问题的几个部分都有证据，或噪声处理后再搜仍没有，就停。不要去改用旧 chat-history-recall 的 FTS 库。
