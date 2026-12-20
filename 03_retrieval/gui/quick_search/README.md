# AIRecall 快速搜索

按 `Win+R`，输入 `adias`，然后回车。快捷方式和同名启动器集中放在当前用户已有的 `%USERPROFILE%\.local\bin`。启动器读取快捷方式的目标并启动仓库中的窗口程序，通过已有的用户 `PATH` 查找。

- 打开后直接输入即可搜索。搜索框上方设有小圆角时间范围标识，显示当前搜索时间范围（`365` 天以内显示 `近30天` 等，全部时间或跨越超过一年时显示 `YY/MM->now`，如 `24/12->now`）；若查询包含 `machine:` / `title:` / `project:` 筛选条件，时间范围标识右侧会并排追加对应筛选小气泡。普通搜索默认查最近 30 天（本机快速缓存）；设置中的「查询天数」默认 `30`，设为 `0` 默认查全部时间（有关键词时将更早的历史排在上方、近期结果排在最底），其它正整数按对应近期天数筛选。空输入时浏览近期消息，滚动加载更多。左右开关同时显示「我的消息」和「Agent 回复」，默认选中左边，点击任一侧或按 `Shift+Tab`（或 `Ctrl+Tab`）切换。
- 聚焦在搜索框且有输入文字时，输入末尾会延迟渐显提示「Tab 加载全部历史」（设置已为「全部时间」或展开完成后显示「已经加载全部历史」）。此时在搜索框按 `Tab` 可切换为全部历史（若已有搜索词会追加加载设定天数以外的其余历史消息，并将近期结果排到列表最底部），顶部时间标识同步切换为全库起止格式；检索时顶部图标转为「搜索中」旋转环，若全库主索引超过 30 天未更新或尚未建立，搜索结束后图标转为琥珀色「已过期」并提示主库最后更新时间。切入后增删搜索框文字不会自动退回，只有在搜索框再次按 `Tab` 才切回 30 天（或设置天数）模式。当查询中使用了 `date:` 指定时间范围时，顶部时间范围气泡直接覆盖显示实际 `date:` 范围（琥珀色描边）并自动按需联动近期缓存与历史主索引，此时按 `Tab` 不生效。
- 匹配正文中实际出现的字符，英文忽略大小写。支持：`空格`（同时出现 / 与）、`OR` 或 `|`（任一出现）、词首 `!`（排除，如 `!UI` / `!旧段`）、`*`（同行懒惰通配，如 `Demo*Preview` / `*Preview` / `Demo*`）、`"引号包裹"`（精确字面短语），以及按字段筛选 `machine:` / `title:` / `project:` / `date:`（支持中文别名与全角冒号 `：`、引号值、`*` 通配和 `!` 排除；`date:` 支持 `YYMMDD`、`YYYY-MM-DD`、`YYYY-MM`、`YYYY`、`today`/`今天`、`yesterday`/`昨天`、`7d`/`30d`、`A..B`/`A->B`/`A~B`、`>=`/`<` 等）。输入 `machine:` / `project:`（或中文别名）时下方实时弹出按根目录会话数量排序的候选项（`↑`/`↓` 选中，`Enter`/`Tab`/点击直接填入输入框）；输入 `date:` 时下方弹出两个 6 位 `YYMMDD` 起止日期输入框（`↓` 进入、`6` 位自动跳至结束框、`Enter` 填入起止范围）及快捷日期按钮。并兼容已有 `AND`/`&`/`与`/`或` 表达式。「我的消息」去除 Codex 注入的规则和环境上下文、Cursor 包装和附件展开、Claude 工具通知及命令回显。
- 命中结果条目的正文统一在单一文本流内以一致字号（`14px`）自适应排版：短消息完整保留，长消息按句界与短句合并规则凝练为「开头句 + 最多 2 处不重复的中段关键词上下文 + 结尾句」（近邻微距或重叠段自动合并，文件名中的 `.` 与版本号不误断句）；省略折行处会接入后续/前续文字并通过 `MosaicFadeElement` 以像素块逐步增大（`1×1`→`5×5`）且逐渐消散的马赛克特效溶入换行首末，省略段中若还有未展示的命中词则在折叠末尾以黄色 `+N{关键词}` 标签提示，全部命中关键词均以扁平斜切黄色手绘马克笔笔刷高亮显示。
- 搜索结果优先显示正文含完整短语的消息，其次考虑匹配的工程名、会话标题和归档文件名。同等相关时，最新消息排在前面；全部历史模式下近期分段整体置于旧历史分段之后。
- 在搜索框按 `↓` 进入结果列表（焦点在搜索框时禁用 `↑`），在列表内用 `↑` / `↓` 选中结果、按 `Enter` 复制完整正文并关闭窗口；在首条结果上按 `↑`、或列表任意位置快速双击 `↑↑` / 按 `Home` 可退回搜索框并回到顶部。焦点位于结果列表条目时按 `Tab` 弹出该对话的完整上下文界面（原搜索界面同步高斯模糊并向后缩小），再次按 `Tab`（或 `Esc`、点击返回/半透明遮罩）退回结果列表；对话界面内参考 T3 Code 仅对「用户发言」使用右对齐气泡，Agent 回复则全宽铺开排版并支持代码块一键复制，`thinking` / `tool_use` / `tool_result` / `command` 等中间步骤默认按组折叠收起（点击可逐条展开查看详情）；打开时自动聚焦命中条目，支持 `↑` / `↓` 在用户消息与 Agent 回复之间逐条切换焦点并自动滚动、鼠标点击任意条切换焦点、`Ctrl+↑` / `Ctrl+↓` 与鼠标滚轮平滑滚屏、`Enter` 复制当前聚焦条完整正文并关闭窗口、`Ctrl+Enter` 复制会话标题与当前聚焦位置摘要并关闭窗口（各条目右上角「复制」按钮仍保留窗口复制）、`PageUp` / `PageDown` 翻页及 `Home` / `End` 跳转对话首尾，底部以半透明灰色状态栏常驻操作提示与当前聚焦条目序号。也可以点条目右侧的「复制」保留窗口复制。
- 在搜索框有输入时按 `Esc` 清空输入、回到最近消息；搜索框为空或焦点在结果列表时按 `Esc` 直接关闭窗口。点击窗口外或右上角 `×` 也可以关闭。
- 搜索框右侧的太阳或月亮按钮切换深色和浅色，下次启动沿用上次选择。
- 在同一个搜索框输入问题，按 `Ctrl+Enter` 发起 AI 问答。回答面板流式显示文字，来源可以点开查看原文，按 `Esc` 或点击搜索框旁的停止按钮可中断生成。
- 齿轮打开设置。AI 问答可选择 Gemini Interactions、OpenAI Chat Completions 或 Claude Messages，设置模型、API 地址、密钥环境变量名和提问快捷键。默认使用 `gemini-3.8-flash` 与 `GEMINI_API_KEY`，Google 官方地址也识别 `GOOGLE_API_KEY`。测试连接只发固定测试文本。
- AI 问答从首轮检索近期缓存和完整的本机历史索引，查用户原话和助手回复，最多三轮，再流式生成回答。如果问题指定日期，就限定在该时段。应用只保存设置，问题、检索内容和回答保留在内存。所选 API 会收到问题和命中的相关内容。

## 构建

在仓库根目录运行，需要 .NET 9 SDK 和能从 `PATH` 调用的 Python。

```powershell
dotnet publish .\03_retrieval\gui\quick_search\QuickSearch.csproj -c Release -o .\03_retrieval\gui\build\quick_search\app
```

用资源管理器「新建 → 快捷方式」创建 `adias.lnk`，将目标设为生成的 `airecall.exe`。将它保存到 `%USERPROFILE%\.local\bin`。移动仓库后重新设置快捷方式目标。

在仓库根目录使用 Visual Studio MSVC 编译原生 Win32 启动器（无 .NET 运行时与 COM 跳转开销），`Launcher.cs` 保留作无 MSVC 时的备选：

```powershell
cmd /c "`"C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat`" && rc.exe /nologo /fo temp\Launcher.res 03_retrieval\gui\quick_search\Launcher.rc && cl.exe /nologo /O2 /MT /W4 /DUNICODE /D_UNICODE /Fo:temp\Launcher.obj 03_retrieval\gui\quick_search\Launcher.c temp\Launcher.res `"/Fe:$env:USERPROFILE\.local\bin\adias.exe`" /link /SUBSYSTEM:WINDOWS /OPT:REF /OPT:ICF user32.lib ole32.lib shell32.lib uuid.lib"
```

若本机未安装 MSVC，也可用 Windows 自带的 .NET Framework 编译器生成备选启动器：

```powershell
& "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe /r:Microsoft.CSharp.dll /r:System.Windows.Forms.dll /win32icon:03_retrieval\gui\quick_search\Recall.ico "/out:$env:USERPROFILE\.local\bin\adias.exe" .\03_retrieval\gui\quick_search\Launcher.cs
```

## 增量刷新

窗口与 Python 查询进程一起启动，先查本机派生缓存 `03_retrieval/AIrecall/data/quick-search.sqlite`。后台并行运行已安装的采集器，按各来源上次成功时间尝试增量采集，首次检查约两天内改动的来源。较早的已归档对话仍可在 30 天窗口内检索。更新时从归档读取发生变化的会话，事务提交后更新搜索结果。旧有 FTS 全库索引仍可通过原有 `build` 入口独立更新。

Antigravity App 的用户输入和助手回复会出现在对应页签，无项目会话显示为「无项目」。首次补齐本机早期会话时，可先运行 `01_collector/scripts/export_antigravity.bat` 和 `airecall.py build`，随后打开 adias。

初次填充缓存、长会话或积压会延长更新。窗口先显示现有缓存，顶部进度环及下方的「刷新中」文字按采集与索引阶段推进，全部成功后填满并一起消失。结果会分批加入当前查询，刷新过程中保留滚动位置。失败的来源显示在窗口底部。每台机器的快速查询缓存位于 Git 忽略的目录，启动与刷新分段耗时日志写入 `03_retrieval/AIrecall/data/adias-refresh.log`。
