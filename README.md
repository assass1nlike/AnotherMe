# AnotherMe

给科研工作者用的每日工作助手。核心想法是把“切换”当成一等数据：每次从一件事换到另一件事，都记下停在哪、回来后的下一步、为什么换。回到一件事时，助手会告诉你上次停在哪；积累一段时间后，能看出你换任务是因为累了还是卡住了。

## 功能

- 一个工作日从“开工”开始、到“收工”结束，可以跨过午夜，不依赖固定时间。
- 开工时助手参考上次的计划、收件箱和服务器上项目的最新进展，拟出今天要推进的 2 到 3 件事。
- 顶部的工作线按任务分段着色，切换点的标记表示原因，悬停可以看到当时停在哪、下一步是什么。
- 切换可以在界面里点，也可以在对话里随口说。
- 随手冒出的想法说一句“记一下……”就进收件箱，收工时再整理。
- 右侧列出正在跑的任务（不是 tmux 会话）：从 GPU 进程和进程树认出每个实验，让模型按启动命令和它所在面板的输出起名字，同一个实验重启后名字和颜色不变。每个任务一种颜色，GPU 的显存和利用率按任务分段着色，别人的进程统一用灰色。
- 也显示各服务器的 GPU 占用。助手可以只读地查看项目的 git 记录、`exps.md` 和 tmux 输出，也可以往指定的 tmux 会话里发话（`tmux_send`），用于让服务器上的 Claude Code 或 Codex 接着做事。
- 收工时统计每件事的实际用时、切换次数和原因，写复盘和明天计划的草稿。
- 对话由 Claude Code、Codex CLI 和 Antigravity 执行：选 Claude 模型时走 Claude Code（Agent SDK），选 GPT 模型时走 Codex，选 Gemini 模型时走 Antigravity 自带的 agentapi。前两者的读写文件、跑命令等工具全部开放，AnotherMe 自己的工具通过本程序的 `/mcp` 端点提供，两边共用一套工具和一份状态。可以配置中转地址；启动时会从中转拉取它支持的模型列表，补进下拉，也可以点“刷新模型”手动更新。
- 一段对话对应一个引擎会话（Claude Code 会话、Codex 会话或 Antigravity 会话），压缩和缓存由它们负责；点“新对话”就换新会话。回复边生成边显示，运行中可以点“停止”。切换模型后，另一个引擎没见过的那几轮会自动补给它。本机仍保留一份文字记录，用于搜索和整理记忆。
- Gemini 只能通过 Antigravity 发请求：micuapi 这类中转会拒绝非 Antigravity 客户端的调用，所以用 Gemini 时 Antigravity 要开着。AnotherMe 的工具通过 Antigravity 的 MCP 提供：每轮对话开始时，程序临时把 `{"mcpServers": {"anotherme": {"url": "http://127.0.0.1:<端口>/mcp"}}}` 写进 `~/.gemini/config/mcp_config.json`（不要带 `type`），Antigravity 建会话时读到后立刻还原，所以你自己开的 Antigravity 会话看不到这些工具，也不占上下文。需要在 Antigravity 里对 MCP 调用选过一次“始终允许”，否则调用会一直停在等待批准。输入框里选 Gemini 时会出现“给模型工具”勾选框，取消勾选则这一轮不挂工具。模型用的是 Antigravity 自带的读写文件、跑命令等工具，不是 Claude Code 或 Codex 的；停止只是前端不再等，Antigravity 里那一轮还会跑完。

## 信息来源

除了服务器，助手也读本机，全部只读：

- 本机文件：`local_list`、`local_read`、`local_search` 可以看任意路径。凭据类文件（SSH 私钥、`.env`、`config.toml`、微信密钥等）一律拒绝读取，因为这些内容会被发到模型接口。
- 本机会话：`search_sessions`、`recent_sessions`、`read_session` 查 Claude Code 和 Codex 的对话。索引在 `data/sessions.db`，只收用户和助手的发言，跳过工具调用和过程旁白，按文件修改增量更新，首次建索引约 20 秒。
- 微信：`wechat_chats` 看最近会话，`wechat_messages` 读某个会话。微信的库是加密的，每次查询前 `workbench/wechat_db.py` 会把有变化的库解到 `data/wechat/`（连同还没合并进主文件的最新消息），耗时一两秒。密钥取自 WeChatDataAnalysis 保存的 `account_keys.json`，所以需要先用它取过一次密钥；密钥只在本机使用，不发给模型。密钥失效时退回它以前解出的旧副本，并说明记录只到什么时候。密钥文件或微信数据目录不在默认位置时，在 `config.toml` 的 `[chats.wechat]` 里设 `keys`、`storage`。
- QQ（导出）：在 QQ 的消息管理器里把会话导出成 txt 或 mht，放进 `data/qq_export/`（可用 `[chats.qq]` 的 `export` 改路径），助手用 `qq_export_chats` 和 `qq_export_messages` 按会话、时间、关键词查，索引在 `data/qq_export.db`，文件改了会自动重读。这是快照，不实时，但完整、不需要登录任何第三方。
- QQ（协议端，可选）：QQ 的消息库是加密的，密钥不落盘（登录时向服务器换取，只存在 QQ 进程内存里），官方也不提供本地接口，所以实时读取要靠协议端：`qq_chats` 看最近会话，`qq_messages` 取历史消息，需要填 `address` 和 `token`（LLBot 等 OneBot 11 实现）。拿到的只是服务器漫游的那部分历史。
- 联网：`web_search` 走模型服务端的网页搜索，返回带来源链接的摘要。
- 飞书日程：`feishu_agenda`、`feishu_upcoming`、`feishu_search`，通过本机 `lark-cli` 查询。先运行 `lark-cli auth login`，日历还需要 `calendar:calendar.event:read` 权限。

## 本机工作目录

助手熟知用户自己维护的目录布局说明（`[workspace]` 的 `layout`，默认是 everlasting 下的 `invisible/tools/routine/workdir-arrangement.md`），每轮对话直接读原文，并附上 `research/` 下各科研项目的索引：阶段（在做或 `others/ideas` 里的尝试中）、`determined.md` 的大小和更新时间、文末写的服务器路径、一句概要。布局里各部分不等权，`research/` 最重要。

`determined.md` 是用户自己写的项目核心文档，项目档案建档和同步时会一并读进去，研究问题、方法、故事以它为准，和 `exps.md` 或 Codex 对话冲突时写进“待确认”。同名的 research 项目自动关联；名字不同或一个仓库对应几条研究线时，在项目的 `docs` 字段里写路径，多份用分号隔开。

## 项目主会话

用户推进每个项目的主要场所是三个客户端里的会话，每个项目在 Claude Code、Codex 桌面端、Antigravity 里各有一个主会话，助手把它们当作了解项目进度的第一来源。

- Claude Code：读桌面端存在本机的会话元数据，只认 pin 的会话（`workbench/ccsessions.py`）。
- Codex 桌面端：读 `~/.codex/state_5.sqlite` 里的项目表和会话表，按工作目录归到项目（`workbench/appsessions.py`）。
- Antigravity：读 `~/.gemini/antigravity/` 下的会话索引和每个会话的 sqlite（对话是 protobuf，按 step 解出用户和助手的文字）。

三者统一在 `appsessions.py`：每轮对话的提示词带上各主会话的最后活动和进展摘要；`read_project_session` 读对话，`session` 可以写 `codex:项目名`、`antigravity:项目名` 指定客户端；`ask_project_session` 发话，让它在原会话里接着跑一轮：Claude 用 `claude -p --resume`，Codex 用 `codex exec resume`，Antigravity 用它自带的 agentapi。Claude 的会话三分钟内有活动时拒绝发送；发送失败时把写进会话记录的那一轮截掉。

项目档案建档和同步时，三个客户端的主会话一起读进去，进展、卡点、下一步优先以它们的最新内容为准。

用户推进每个项目的主要场所，是他在桌面端 Claude Code 里 pin 的会话，助手把它们当作了解项目进度的第一来源。`workbench/ccsessions.py` 直接读桌面端存在本机的会话元数据（标题、是否 pin、工作目录、对应的 CLI 会话 id、最近一轮的状态摘要），按工作目录对应到项目；对话记录本机会话在 `~/.claude/projects` 下，SSH 会话从服务器上读。

- 每轮对话的提示词里带着每个 pin 会话的最后活动时间和状态摘要。
- `read_project_session` 读某个会话的对话；项目档案建档和同步时，也会把主会话的新内容读进去，进展、卡点、下一步优先以它为准。
- `ask_project_session` 给会话发话：用 `claude -p --resume <CLI 会话 id>` 在原会话上接着跑一轮，回复留在原会话的记录里。会话三分钟内有活动（用户可能正开着）时拒绝发送；没跑起来时（鉴权、额度、网络）自动把这一轮从记录里撤掉。本机会话需要在 `[claude_code]` 里给一个能给 Claude Code 用的 token，桌面端的凭据是运行时注入的，独立运行的 `claude` 拿不到。

## 服务器档案

每台服务器一份档案（`data/servers/<服务器>.md`），回答“这台机器上有什么、哪些还在动、哪些可以清理”，和项目档案互补：项目档案回答“这个项目做到哪了”。

`survey_server` 一次登录收齐硬件（GPU 型号和数量、核数、内存）、各挂载点用量、各目录体积和最后修改时间、git 仓库的最近提交、tmux 会话和它的工作目录、正在跑的进程（含工作目录）、conda 环境、最近两周有改动的文件，再整理进档案。一台约一分钟。档案分一句话、机器、存储、目录与内容、活跃的工作、环境与工具、可能是废弃的、待确认、勘察记录几节；勘察记录只追加，其余节只改受影响的，旧版本在 `data/servers/.history/`。

这些机器多由多人共用，档案只记 zangyihe 名下的内容，别人的目录只记名字和大致活动。

## 提问与长期记忆

助手对自己和研究的认识不完整，靠不停向用户提问补。问题汇在 `data/questions.db`，来源有三个：项目档案和服务器档案的“待确认”一节、个人档案还空着的节、对话里发现但当场不适合问的缺口（`add_question`）。

关于你本人的记忆在退出时整理：关掉主程序（终端里按 Ctrl-C 或关窗口）那一刻，把这段对话整批交给模型判断有没有关于你、以后仍然成立的信息（身份、偏好、习惯、作息、关系、长期目标、状态变化），有就写进个人档案对应的节，重复的不写，被推翻的旧条目移进“历史”；对话里暴露出的、值得追问的事进问题队列。整理没跑完就退出了，下次开工时补上。对话很长时按 40 条或 3 万字分批，一次一段调用。

问题尽量做成选择题：个人档案的种子问题直接写好选项，档案里的问题第一次取出时让模型按内容设计 4 到 8 个具体选项，点一下就答，也可以自己写。界面左侧的“待问”区打开就列着这些问题。开工时助手取出 1 到 2 个，跟今天的计划一起问。排序是先研究上的决定和个人习惯，服务器上的琐事垫后；能从机器上查到答案的问题（比如“这个目录是什么”）不入库，交给勘察脚本自己查。问过的至少隔一天再问，答过的用 `answer_question` 记录，答案写回对应档案：个人档案的写进相应一节，项目和服务器档案的进“已确认”，下次同步时并进正文。

## 项目档案

助手对每个项目的了解记在一份项目档案里（`data/projects/<项目>.md`），分为一句话、研究问题与假设、方法、目前的结论、正在跑的实验、卡点与待解决、决策记录、下一步、待确认、历史几节，结论都标明出处（exps.md 的哪一节、哪个 commit、哪天的对话）。档案有三个更新来源：

- 首次建档：通读服务器上的说明文档、完整的提交历史、整份 `exps.md`，以及在项目目录里开过的全部 Codex 会话。
- 增量同步：每次开工时在后台进行，只读上次同步以来的新提交、`exps.md` 的新改动（和本地缓存的上一版比对，包括还没提交的部分）和新的 Codex 对话。
- 收工沉淀：把当天对话和切换记录里关于这个项目的信息写进去。研究问题和方法不会被自动改动，相关的变化先写进“待确认”。

Codex 会话由 `workbench/codex_extract.py` 在服务器上提取（只用 Python 标准库），只取用户的发言和 Codex 的正式回复，跳过工具调用、工具输出、过程旁白和自动注入的上下文，按会话的工作目录归到项目。一个活跃项目几百 MB 的会话记录，提取后通常只剩十几万到几十万字。不想读取时，在 `config.toml` 里设 `codex = false`。

每次更新只改受影响的节，其余保持原文；改写前的版本存在 `data/projects/.history/`。对话时，今天计划里的项目会带上档案全文，其他项目只带一句话摘要；档案不够细时，助手会到服务器上搜索代码和实验记录、查 Codex 对话原文，或者查过往的对话。

档案也可以在界面右侧点项目名直接查看和编辑。

## 日期进度

双击 `progress.bat` 打开，是一个独立窗口（Edge 的应用模式，没有 Edge 时用 Chrome），和 AnotherMe 主程序互不影响，关掉窗口程序就退出。它读取研究目录（环境变量 `RESE`，没设置时用 `config.toml` 里 `[progress]` 的 `root`）下除 `skills`、`ideas`、`empirical` 外各子文件夹的 `determined.md`，可以直接编辑。

顶部的“墨”选择编辑日期，之后打的每个字都记为这一天写的，每天有自己的墨色；删掉的字直接消失。右栏列出各日期写了多少字，单击跳到该日期的下一处内容，双击换成这天的墨。正文右侧的细条是整份文档的墨迹图，标出各天写的内容在什么位置，点击可以跳转。鼠标停在文字上，会显示这段是哪天写的。选中一段已有文字后按 `Ctrl+D`、点底部浮出的按钮或右键，可以把它改标为当前日期，也可以清除日期，文字本身不变。停止输入 1.2 秒后自动保存，`Ctrl+Z`/`Ctrl+Y` 撤销和重做。

`determined.md` 本身保持纯 markdown，日期信息存在同目录的 `.determined.dates.json` 里。如果 md 在别处被改过，打开时顶部会提示，让你选改动部分记为哪天；如果两边同时有没保存的改动，会让你选保留哪边。开始使用前已有的内容显示为“开始记录前就有”。

## 角落清单

双击 `checklist.bat` 打开，是屏幕右上角的一个置顶小窗口，每条都是一行可以直接改的文字，独立运行，不需要开主程序。

- 写：底部“写一条”里回车添加；在某条里回车，在它下面新开一条；清空一条后再按退格，删掉这条。
- 排序：拖左边的把手，或在这一条里按 `Alt+↑`/`Alt+↓`。第一条左边有一道暖色，表示眼下最要紧的事。
- 收起和展开：收起时窗口完全隐藏，不占屏幕。按 `Ctrl+Alt+L`，或者把鼠标移到屏幕右上角停 0.4 秒，就会展开；点右上的“—”或按 `Esc` 收起。要求停留，是为了避免点最大化窗口的关闭按钮时误触。
- 再次运行 `checklist.bat` 不会开第二个，而是把已有的展开。

条目存在 `data/checklist/items.json`，每次增、删、改、移动都带着时间追加到 `history.jsonl`；改一条时，停手 2 秒或离开这一行才记一次，避免历史里全是半句话。主程序的助手每次对话都能看到当前条目，也能查编辑历史，但不会改它。角落、快捷键和宽度可以在 `config.toml` 的 `[checklist]` 里改（`corner` 取 `top-right`、`top-left`、`bottom-right`、`bottom-left`）。

完整的使用说明在 `docs/manual.html`，用浏览器打开即可。

## 使用

```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy config.example.toml config.toml
```

在 `config.toml` 里填好模型的 key 和服务器，然后双击 `start.bat`。它在独立窗口里打开 AnotherMe，不开命令行窗口；点窗口的叉只是缩到托盘，左键托盘图标重新打开，右键选“退出”才真正退出，退出前会先整理好记忆。再次双击 `start.bat` 会把已有窗口拿出来，不会开第二个。想用浏览器打开时运行 `.venv\Scripts\python -m workbench --browser`。运行日志在 `data/workbench.log`。

服务器通过本机 `~/.ssh/config` 里的 Host 名连接，需要已经配好免密登录。

对话需要本机装有 `claude`（Claude Code）和 `codex` 两个命令行工具；Claude 模型用 `[[models]]` 里的 key 和 `base_url` 鉴权，不读你自己的 Claude Code 配置和 `CLAUDE.md`。想用 Gemini 时在 `[[models]]` 里加一项 `provider = "gemini"`、`model` 填 Antigravity 里的模型 id（例如 `gemini-4-neon`），并保持 Antigravity 开着。

## 结构

- `workbench/core.py`：数据和业务逻辑，存储在 `data/workbench.db`（SQLite），档案在 `data/profile.md`。
- `workbench/agent.py`：助手的提示词和工具。
- `workbench/survey.py`：服务器勘察和服务器档案（`data/servers/`）。`workspace.py` 读本机目录布局和 research 索引。`ccsessions.py` 读写桌面端的项目主会话。`localrepo.py` 让本机项目也能建档。`jobs.py` 从 GPU 和进程数据认出正在跑的任务，给它们起名、配色、按任务切分 GPU 用量。
- `workbench/ask.py`：提问队列和回答的归档。`memlearn.py` 从对话里提炼个人档案的更新。
- `workbench/memory.py`：项目档案的建立、同步和沉淀。
- `workbench/engines.py`：对话内核，Claude 走 Claude Code（Agent SDK），GPT 走 Codex CLI，负责会话接续、流式事件和停止。`gemini.py` 是 Gemini 这一路，借 Antigravity 的 agentapi 发话、从它的会话库里读回复。`mcptools.py` 把助手的工具做成 `/mcp` 端点供引擎调用。
- `workbench/llm.py`：对两种模型接口的直接封装，只用于档案和记忆的整理。
- `workbench/remote.py`：通过 ssh 只读地查看服务器。
- `workbench/sources.py`、`sessions.py`、`chats.py`、`feishu.py`、`websearch.py`：本机文件、本机会话、聊天记录、飞书日程和联网检索。`wechat_db.py` 负责解密微信的库，`qq_export.py` 读 QQ 导出的聊天记录。
- `workbench/server.py`：HTTP 接口。
- `web/`：界面。
- `progress/`：日期进度。`store.py` 负责日期的记录和对齐，`__main__.py` 是本地服务和窗口启动，`web/` 是界面。
- `checklist/`：角落清单。`store.py` 是条目和编辑历史，`__main__.py` 是窗口、快捷键和角落唤出，`web/` 是界面。

`data/` 和 `config.toml` 是个人数据，不进版本库。设置环境变量 `WORKBENCH_DATA` 可以换数据目录。
