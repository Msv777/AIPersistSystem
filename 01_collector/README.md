# 层 1：采集适配层 (Collector & Adapter Layer)

## 职责
仅负责侦测、解析各 Agent（Cursor、Claude Code、OpenAI Codex 等）的本地底层存储，提取完整对话（含上下文、思考过程、工具入参 tool_use 及工具返回结果 tool_result），并转化为标准中立格式（Neutral JSONL）。

## 目录规划
- `Cursor/`: [mikhailsal/cursor-chronicle](https://github.com/mikhailsal/cursor-chronicle) 的克隆。解析和导出都用它，不另写 Cursor 解析器。
- `CodexSessionExport/`: [MeXenon/codex-session-export](https://github.com/MeXenon/codex-session-export) 的克隆（Apache-2.0）。Codex 的解析在这里；公开版通过 `setup_upstreams.ps1` 按固定 commit 拉取。不要改这个目录里的文件。
- `common/`: 层 2 JSONL 的黏合。`cursor_jsonl.py` 把 chronicle 读出的消息写成层 2 统一中立 JSONL（含模型配置、上下文占用与思考耗时等元数据），`workspace_index.py` 合并每台机器的工程路径映射。
- `scripts/` 提供 Cursor、Codex、Claude 和 Antigravity 的离线采集入口，各有 `.bat` 供人工运行。辅助补采脚本包括 `export_lost_prompts.py`（工作区 `aiService.prompts` 残留）。
- `common/cursor_full_history.py`：胶水层读全部 bubble（含被改写挤出主线的），不改 vendored `cursor_chronicle`。
- `common/claude_sources.py`、`common/claude_archive.py`：Claude 只读快照、Desktop 关系与官方 SDK 离线历史 API 的胶水，不修改 SDK。

## 选型结论
- Cursor 现用 [mikhailsal/cursor-chronicle](https://github.com/mikhailsal/cursor-chronicle)（AGPL-3.0），目录 `01_collector/Cursor`。只读 `state.vscdb`。运行前设置 `PYTHONPATH` 为该目录，`PYTHONIOENCODING=utf-8`。列出：`python -m cursor_chronicle --list-all --limit 5 --desc`。搜索：`python -m search_history 关键词 --limit 5`。不要跑 `--backup` / `--restore`。
- 给层 3 检索与浏览用的导出不走 chronicle 自带的 Markdown。运行 `scripts\export_cursor.bat`（或 `python scripts\export_cursor.py`）。它仍用 chronicle 读库，写出统一中立 JSONL（format v2）：每条用 bubble 的 `createdAt`，思考、工具调用、终端命令分成不同 content 块，并附带 `cursorMeta` / `message.model` / `cursorModel` 等结构化元数据。落点：`02_storage/sessions/cursor/<机器名>/<工程>/<年-月>/*.jsonl`。
- Codex：`scripts\export_codex.py` 只调用上面的克隆。它按上游给出的会话分组，丢掉 `thread_source` 不是 `user` 的记录，写成和 Cursor 相同的中立 JSONL（v4 起同时在首行 `codex_archive_metadata` 与逐条消息附带模型、推理档位与 Token 用量）。解析规则跟着上游仓库走。
- 外置工具放 `temp/tools/`（C2），其它临时文件也放 `temp/`。

## 本机缓存与多机升级

Cursor/Codex 增量状态及 Cursor 运行日志写入外层 `01_collector/state/<machine>/`，由外层现有 `.gitignore` 排除，而且位于 `02_storage` 仓库之外。因此另一台机器即使尚未拉取层 2 新忽略规则，Sync.bat 的 git add -A 也不会提交新缓存。首次运行可读取旧公共状态以延续增量缓存，但只写新目录。旧公共缓存和日志已从 Git 移除并被层 2 忽略；不要强制添加它们。另一台机器按“先更新外层工具、执行新版采集、再同步层 2”的顺序升级，不会再修改待删除的旧公共缓存。缓存缺失时由采集器重新计算。

Claude 的 `sync/claude-<machine>-export-state.json` 是归档路径与完整性清单，参与历史及附件校验，继续按机器保存于 Git，不能当作可丢弃缓存删除。

## JSONL 分片
采集器共享 archive_shards 写入器，每片最多 48 MiB。第一片保留原名，后续 .part000002.jsonl 等由 .parts.json 清单排序。旧归档迁移及只读验证入口为 scripts/shard_archive.py（--check），详见项目文档。

## 内联媒体外置（1# + Git LFS 兼容）
共享模块 `common/media_assets.py` 统一将内联 Data URI（`>=4096` 字符非 SVG，严格 Base64 校验）、结构化 `image`/`document`/`audio`/`video` 块与 `toolUseResult.file.base64` 按 SHA-256 抽离至 `02_storage/assets/<source>/<machine>/media/<h[:2]>/<sha256>.<ext>`，正文改写为轻量引用（`archive-media://`、`archive_media_ref`、`archiveMedia`、`image_ref`），已接入 Codex（`v5|`）、Claude（`schema=2`）、Antigravity 与 T3 Code。`verify_asset_sha256()` 同时兼容已物化二进制与未拉取的 Git LFS 指针校验。历史归档迁移及只读核验入口：`python 01_collector/scripts/migrate_inline_media.py --check`。

## Codex 源快照与格式转换

`export_codex.bat` 仍调用原入口。胶水用成熟 Zstandard 库在项目 `temp/` 中准备压缩/明文源快照，再交给上游解析器，只将其当前输出转换为统一 JSONL。默认读取 `~/.codex`，自动忽略 T3 Code 运行环境注入的 `CODEX_HOME`（避免与 `export_t3code.bat` 重复归档 T3 Code 对话），需要手动指定目录时可传 `--codex-home PATH`。时间戳、标识、顺序和正文均沿用上游；上游折叠运行中记录或重写旧结果时允许更新，不比较旧消息、不补回临时快照。缓存版本 `v3` 使已扫描会话首次重新转换。源缺失、空扫描、坏压缩帧或坏 JSONL 仍阻塞整批发布；未扫描的会话归档保留，旧文件版本由 Git 保存。`export_codex.bat --dry-run` 校验本次读取与输出计划，不写层 2。

新机器先在项目根运行 `python -m pip install --no-cache-dir --no-compile --only-binary=:all: --target temp/tools/python -r 01_collector/requirements-codex.txt`。不安装到系统 Python，依赖目录不入库。详见项目文档。

## Claude Code / Desktop Code

首次使用 Python 3.10+，在项目根安装到专用便携目录：

```powershell
python -m pip install --no-cache-dir --no-compile --only-binary=:all: --target temp/tools/claude-python -r 01_collector/requirements-claude.txt
01_collector\scripts\export_claude.bat --dry-run
01_collector\scripts\export_claude.bat
python 03_retrieval/AIrecall/airecall.py build
```

固定官方 `claude-agent-sdk==0.2.170`，只调用本地历史 API，不启动 Claude 或模型。SDK 构建有效消息链；原始 JSONL 全部事件另外原样保留，未知字段、sidechain、thinking、工具入参和返回不会因 SDK 的语义过滤而丢弃。

默认读 `CLAUDE_CONFIG_DIR` 或 `~/.claude`；Windows 自动发现 `~/AppData/Local/Claude-Data/*` 下的 Desktop Code 索引。可用 `--claude-home PATH`、重复的 `--desktop-dir PATH` 和 `--machine NAME` 覆盖。只导出 Desktop 索引中的标题、身份及关系白名单，不复制账号配置。

主会话、用户 Fork、旧 CLI 段、子 Agent 各自归档；首行 `claudeArchive` 保存稳定身份和父子关系。正文中继承的原始 `sessionId` 不会覆盖归档身份。输出位于 `02_storage/sessions/claude/<machine>/<project>/<YYYY-MM>/`，识别出的完整工具输出和文件附件另存 `02_storage/assets/claude/<machine>/`；文本工具输出补充为可检索的 `tool_result`。普通 Desktop 未落盘的临时 BTW 不在采集范围。

先冻结并校验整批源数据再发布。仅未写完的最后一行暂缓，坏中间行阻止发布。源压缩、改写或漏扫不会删除已有原始事件；用完整事件哈希及出现次数保留历史并集，修改后的同 UUID 事件也保留。归档和附件校验 SHA-256；缓存不能绕过损坏检查。缺失引用会在结果中明确计数，不能从未保存或已删除的数据恢复内容。详见项目文档。

## Antigravity App

在仓库根运行，使用 Python 标准库。

```powershell
01_collector\scripts\export_antigravity.bat --dry-run
01_collector\scripts\export_antigravity.bat
python -B 03_retrieval/AIrecall/airecall.py build
python -B 03_retrieval/AIrecall/quick_search.py --archive-only --refresh-only
```

- 默认读取 `%USERPROFILE%\.gemini\antigravity`。可用 `ANTIGRAVITY_HOME` 或 `--antigravity-home PATH` 指定数据目录。打开 adias 时，若目录存在会后台采集近期变更。人工采集覆盖整个本机 App 历史。
- 将每会话 SQLite 主库与现有 WAL、完整 JSONL 及相关文件冻结在工作区 `temp/` 内，只查询副本。保留日志原始顺序和同一步多次出现的记录。主库中的原生调用 ID 用于配对工具入参与结果，引用的 `output.txt` 可还原全文。大输出与任务日志保存在原生归档。原始 SQLite BLOB 和外置文件分块用 `base64` 或 `zlibBase64` 保存，后者先 Base64 解码再 zlib 解压。
- 会话写入 `02_storage/sessions/antigravity/<machine>/<project>/<year-month>/<id>.jsonl`。源明确标记 `outside-of-project` 的会话使用 `_no_project` 目录，adias 显示「无项目」。标题和归属以归档元数据更新，文件路径继续使用首次归档位置。原生归档与媒体位于 `02_storage/assets/antigravity/<machine>/`，由会话首行关联。
- 本版以本机 App 读取为验收范围。只有简版日志或无法读取正文的旧 `.pb` 会话会体现在计数中。已有会话遇到日志或主库缺失时保留原归档。若源中有异常 JSONL 或已知格式的 SQLite 读取错误，本批次在写入前停止。

已在本机 App 数据上验证用户输入、规划回复和工具调用的 Protobuf 字段。字段参考 [txcript 的 Antigravity 格式记录](https://github.com/skillsynchq/txcript/blob/main/docs/formats/antigravity.md)。

复用评估使用 `txcript 0.14.4` 在隔离的只读快照上导出 10 个本机桌面会话。现有归档中 3,262 条已配对结果的 ID 均能对上，3,036 条正文逐条一致。其导出未保留本机归档中的 160 条用户原话，外置结果仍需依据桌面 App 的步骤记录补齐。DoubleAgent 的公开解析器对工具参数输出摘要。保留当前解析方式可以继续使用已验证的步骤关联，省去维护两套投影和补全逻辑。 [txcript 固定版本](https://github.com/skillsynchq/txcript/releases/tag/v0.14.4) · [DoubleAgent Antigravity 解析器](https://github.com/seanthegeek/doubleagent/blob/main/analyzer/doubleagent/parsers/antigravity.py)

Windows 若将 `.gemini` 迁移到另一盘后在原位置建立 Junction，默认入口继续走原路径。采集器使用真实路径校验文件归属，识别日志中经由 Windows 用户目录或迁移目标记录的工具产物和附件路径。

## T3 Code

在仓库根运行，仅使用 Python 标准库与现有共享模块，无需关闭运行中的 T3 Code。

```powershell
01_collector\scripts\export_t3code.bat --dry-run
01_collector\scripts\export_t3code.bat
python -B -u 03_retrieval/AIrecall/airecall.py build
python -B 03_retrieval/AIrecall/quick_search.py --archive-only --refresh-only
```

- 默认读取 `%USERPROFILE%\.t3`（可通过 `T3CODE_HOME` 或 `--t3code-home PATH` 覆盖）。仅在存在新增或更新 Thread 时，在 `temp/` 内通过 SQLite Online Backup API 一致性备份 `userdata/statev2.sqlite` 后离线解析；全部无变更时只做毫秒级只读预检。
- 主归档写入 `02_storage/sessions/t3code/<machine>/<project>/<YYYY-MM>/<safe_id>.jsonl`；`No project`（或 `scratch` 目录）归入 `_no_project` 并显示为「无项目」；`rolled_back` 运行标记 `isSidechain=true`。用户附件、内联 Base64 图片及超大外置输出分别保存在 `02_storage/assets/t3code/<machine>/{attachments,media,native}/`。
- 对 `antigravity` 驱动在 `statev2.sqlite` 中缺失的 `Read` / `edit_file` / `search_web` 等工具输出，优先从托管侧车 `userdata/providers/antigravity/<hash>/antigravity-acp/` 补全并展开 `output.txt`。若遇 T3 Code 版本波动导致侧车异常或新类型出现，**不阻塞主归档发布**，受影响侧车留空并在返回 JSON（`agentNotice`）、`stderr` 及 `01_collector/state/<machine>/t3code-export.log` 输出版本号、migration 与错误详情；核心 `statev2.sqlite` 损坏仍阻断发布。详见项目文档。

