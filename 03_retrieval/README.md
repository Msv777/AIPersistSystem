# 层 3：AI 读回与人工查找层 (Retrieval & Interaction Layer)

## 职责
消费第 2 层的 JSONL，同时服务人类浏览和 AI 读回。

## 现有内容
- `gui/quick_search/`：[AIRecall 快速搜索](gui/quick_search/README.md)（`adias`），Windows WPF 正文搜索与完整对话浏览浮窗，支持暗/亮主题、按机器/项目/标题/日期筛选与 AI 问答。编译产物输出到 `gui/build/quick_search/app/`（不入库）。
- `AIrecall/`：本机 SQLite FTS5 检索（`airecall.py`）与快速搜索后端（`quick_search.py`）。查的是 `02_storage/sessions/**/*.jsonl`，没有后台进程。索引在 `AIrecall/data/index.sqlite`，不入库。用法见该目录 README。

`quick_search` 和 AIrecall 支持 `.parts.json` 未压缩分片，会话仍显示为一个条目，搜索、分页及导出覆盖全部片。格式详见项目文档。

- 装到 `%USERPROFILE%\.local\bin` 后，按 `Win+R` 输入 `adias` 打开。
