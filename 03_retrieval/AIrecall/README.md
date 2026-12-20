# AIrecall

层 3 的关键词检索。引擎是 Python 标准库自带的 SQLite + FTS5（`unicode61` 分词），不依赖任何外部程序、不跑后台服务。架构照搬旧 `chat-history-recall` skill 已经验证过的设计（单表、按 kind 排序、FTS5），区别只是数据源换成了已经导出好的 `02_storage/sessions/**/*.jsonl`，而不是实时读 Cursor 的 vscdb——这样 Claude Code、Codex 等其他采集器导出的会话也能被同一份索引检索到。

之前基于 Meilisearch 的方案已经删除（`bin/meilisearch.exe`、`data/` 索引缓存、`meilisearch/` submodule）。放弃它的原因：本地索引用不到它的分布式/排序插件能力，换来的代价是一个常驻进程、HTTP 往返、以及一次全量建库要 9.6 小时（200 条/批同步提交）。SQLite FTS5 本来就是旧 recall 已经用过的成熟方案，复用它比再引入一个新依赖更符合"低维护"的要求。

## 布局

- `airecall.py`：唯一的脚本，建索引 + 查询。
- `data/index.sqlite`：本机索引，不入库，删掉后 `build` 可重新生成（全量通常几分钟，不是几小时）。

## 用法

```text
python airecall.py build                 # 增量：只重新解析 mtime/size 变化过的文件
python airecall.py build --rebuild       # 全量重建
python airecall.py search "关键词1" "关键词2" [--project P] [--since 2026-01-01] [--limit 15]
python airecall.py context --session <会话id> --seq <序号> --window 8
python airecall.py list-conv --keyword 关键词
```

## 和旧方案的几个区别

- **不截断。** 索引里的正文不设字数上限（旧 Meilisearch 方案正文上限 20000 字、工具/思考上限 800 字）。`context` 直接重新读归档的原始 JSONL 文件，拿到的永远是完整原文。
- **标题会被搜到。** 会话标题单独存一行（`kind='title'`），排在同类结果最前面。
- **一张表，不分 scope。** 旧 Meilisearch 方案把正文和工具/思考拆成 `messages`/`activity` 两个索引，每轮要分别查两次。这里合并回一张表，按 `user/text → assistant/text → tool → think` 排序，和旧 `chat-history-recall` 的排序规则一致。
- **分支默认也会被搜到，但排在后面。** 被编辑覆盖的旧分支、从别的会话复制来的历史（`01_collector/common/cursor_jsonl.py` 里标记的 `isSidechain`/`cursorBranch`）默认也能命中——有几个真实案例显示分支里的信息在主线里完全找不到。结果里标 `"branch": true`，排序上排在同优先级的主线之后。需要彻底排除时加 `--main-only`。
- **没有后台进程。** 没有端口、没有密钥文件、没有需要手动 `stop` 的服务；`build` 跑完就退出。

## 分片读取
.parts.json 描述一个完整会话；只索引首片入口，后续片按顺序合并。消息 seq、context 跨片连续，增量指纹包含所有分片及清单。

Claude 归档使用首行 `claude_archive_metadata` 提供的统一身份；Fork / 子 Agent 继承的原生 `sessionId` 不会覆盖父会话或其它机器的索引。`claude_archive_asset` 补充行中的完整工具输出按普通 `tool_result` 索引，仍保留原始预览事件。
