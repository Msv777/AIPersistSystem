# AIPersistSystem

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

跨设备、基于 Git 的多客户端 AI 对话记忆归档与极速检索系统，支持 **Cursor、Claude Code / Desktop、OpenAI Codex、Antigravity、T3 Code** 离线保真采集。

> 本仓库为受控去敏发布的公开版本，采用 **Apache License 2.0** 协议（详见 [`LICENSE`](LICENSE)）。不包含任何个人归档数据，也不直接打包第三方开源组件源码（详见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)）。

---

## 三层解耦架构

![三层解耦架构](doc/assets/architecture.svg)

- **层 1 · 采集适配层（`01_collector/`）**：只读快照 / SQLite Online Backup 不锁库，将各客户端底层存储转为统一中立 JSONL（完整保留 `thinking`、`tool_use`、`tool_result`、内联代码块与元数据），超大内联媒体按 SHA-256 外置。
- **层 2 · 统一存储与多机同步层（`02_storage/`）**：由用户自建**私有 Git 仓库**承载，按 `<source>/<machine>/<project>/<YYYY-MM>` 分片，逐机器目录隔离实现多设备并集零冲突，大单会话按 48 MiB 自动分片（`.parts.json`），媒体文件建议配 Git LFS。
- **层 3 · 检索与交互层（`03_retrieval/`）**：本机无后台常驻的 SQLite FTS5 全库索引（`AIrecall`），配合 Windows 桌面端全键盘流快速搜索浮窗（`adias`），索引随时可一键重建。

完整设计原则与目录规范见 [`doc/ARCHITECTURE.md`](doc/ARCHITECTURE.md)。

---

## 层 3 体验：`adias` 全键盘流快速搜索与对话浏览

按 `Win+R` 输入 `adias` 回车即可毫秒级唤起，全程**无需鼠标**即可完成检索、筛选、展开上下文、复制与 AI 追问（以下均为虚构演示数据）：

### 1. 关键词检索、多维筛选与实时高亮

![adias 快速搜索真实截图](doc/assets/adias-search-demo.png)

- **直觉筛选语法**：支持 `project:` / `machine:` / `title:` / `date:`（含中文别名与补全候选）、`!` 排除、`*` 通配符、`OR` / `|` 与 `"精确短语"`。
- **双速检索**：默认毫秒级查最近 30 天本机缓存；按 `Tab` 一键切入全库 FTS5 历史，按 `Shift+Tab` 切换「我的消息 / Agent 回复」。
- **内置流式 AI 问答**：搜索框输入自然语言问题后按 `Ctrl+Enter`，自动多轮召回历史上下文并流式生成回答（支持 Gemini / OpenAI / Claude 协议，仅通过环境变量读取 API Key）。

### 2. 按 `Tab` 展开完整对话上下文

![adias 完整对话展开真实截图](doc/assets/adias-conversation-demo.png)

- 在结果列表按 `Tab` 立即展开该会话完整上下文并自动定位到命中条目，原搜索窗口平滑退景。
- 中间步骤（`thinking` / `tool_use` / `tool_result`）默认按组折叠；全键盘操作 `↑`/`↓` 逐条聚焦、`Ctrl+↑`/`↓` 滚屏、`Enter` 复制当前条并退出、`Tab`/`Esc` 秒回结果列表。

更多快捷键、配置与构建方法见 [`03_retrieval/gui/quick_search/README.md`](03_retrieval/gui/quick_search/README.md)。

---

## 快速开始

### 1. 拉取上游解析依赖并初始化本地存储目录

```powershell
# 拉取 Codex 上游解析器 (Apache-2.0) 并创建空的 02_storage/ 目录
powershell -ExecutionPolicy Bypass -File .\setup_upstreams.ps1

# 如需同时启用 Cursor 采集（将额外拉取 GNU AGPL-3.0 的 cursor-chronicle）
powershell -ExecutionPolicy Bypass -File .\setup_upstreams.ps1 -IncludeCursor
```

建议将 `02_storage/` 初始化为你自己的**私有 Git 仓库**（建议配合 Git LFS 托管 `assets/**/media/**`），以便跨设备增量同步你的对话归档。

### 2. 安装便携依赖（不污染系统 Python）

根据需要采集的客户端，将依赖安装到工作区 `temp/tools/`：

```powershell
# Codex 压缩源支持
python -m pip install --no-cache-dir --no-compile --only-binary=:all: --target temp/tools/python -r 01_collector/requirements-codex.txt

# Claude Code / Desktop 离线历史支持
python -m pip install --no-cache-dir --no-compile --only-binary=:all: --target temp/tools/claude-python -r 01_collector/requirements-claude.txt
```

### 3. 运行离线采集（先 `--dry-run` 预览）

```powershell
01_collector\scripts\export_codex.bat --dry-run
01_collector\scripts\export_codex.bat

01_collector\scripts\export_claude.bat --dry-run
01_collector\scripts\export_claude.bat

01_collector\scripts\export_antigravity.bat --dry-run
01_collector\scripts\export_antigravity.bat

01_collector\scripts\export_t3code.bat --dry-run
01_collector\scripts\export_t3code.bat
```

详细采集器说明见 [`01_collector/README.md`](01_collector/README.md)。

### 4. 构建本机 FTS5 索引与 `adias` 浮窗

```powershell
# 构建/增量更新本机 SQLite FTS5 全库索引
python 03_retrieval/AIrecall/airecall.py build

# 命令行检索示例
python 03_retrieval/AIrecall/airecall.py search "关键词" --limit 10

# 编译 Windows WPF 快速搜索浮窗（需 .NET 9 SDK）
dotnet publish .\03_retrieval\gui\quick_search\QuickSearch.csproj -c Release -o .\03_retrieval\gui\build\quick_search\app
```

---

## Agent Skill 模板

`doc/agentSkills/` 提供了可直接挂载到 AI Agent 的历史召回 Skill 模板，使用前请将其中的 `<REPO_ROOT>` 替换为你本机的仓库绝对路径。

## 许可证

- 本仓库自有代码、脚本与文档采用 [Apache License 2.0](LICENSE)。
- 第三方上游组件及各自许可证见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
