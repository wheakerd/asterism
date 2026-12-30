# Asterism 设计说明

English version: [design.md](design.md)

本文说明 Asterism 为什么这样实现：采用了哪些现成机制、放弃了哪些、几处推断顺序是怎么定的，以及哪些行为还没有在真实会话里验证过。代码注释和 README 里提到“见设计说明”的地方都指向这里。

写作时的环境：Fedora 45（Linux x86_64）、Claude Code 2.1.352、Orca 1.4.326。

结论的来源分三类，文中用标记注明：

| 标记 | 含义 |
| --- | --- |
| 【实测】 | 在开发机上用只读命令或自动化测试亲自看到的结果 |
| 【文档】 | Claude Code 官方文档 `code.claude.com/docs`（2026-12-29 查阅）或命令的 `--help` 原文 |
| 【未核实】 | 文档没写清，或者要拉起真实会话才能确认。开发期间没有拉起过真实会话，这些路径只用替身测过 |

凡是“会话真的被拉起、被唤醒、被关闭之后的表现”，一律属于【未核实】，清单见第 9 节。

## 1. 总体设计

### 1.1 形态

Asterism 是一个 Claude Code 插件加一个独立可用的命令行工具 `asterism`，只用 Python 3 标准库。

- 主干自建：文件邮箱、登记册、hook 处理器。
- 会话的生命周期交给现成工具：Claude Code 后台会话（`claude --bg`、`claude stop`、`claude --resume`）、Orca 终端（`orca terminal create`、`orca terminal close`）、tmux。
- 岗位是数据，不是代码。项目根目录的 `POSITIONS.md`（岗位表）是唯一的岗位来源，脚本只读表办事。
- 岗位之间靠独立会话和信件协作，不用子代理。

### 1.2 没有采用的现成机制

| 机制 | 不当主干的理由 |
| --- | --- |
| Orca orchestration（`orchestration send`、worker 树） | 信按 Run、Dispatch、终端句柄寻址，没有“岗位”这一层，“发到 `manager` 邮箱、由投递员挑一个空闲会话”的映射无论如何要自己做。worker 可以再起 helper，但嵌套有上限，具体数字在命令行帮助里查不到【未核实】，五级岗位用 worker 树表达不了。Orca 在需求里是可选的打开方式，主干不应该在 Orca 没开时就不能用 |
| Orca 的 `orchestration worker-start` | 会把会话纳入 Orca 的 Run 和 Dispatch 体系，会话要按 Orca 的规矩回报，和岗位邮箱是两套 |
| Claude Code 跨会话消息（`SendMessage`、`ListAgents`） | 是模型调用的工具，不是脚本接口；没有持久邮箱，收件会话不在就发不出去；长时间互相应答会被节流，之后要人工敲一句话才恢复【文档】。对无人值守的流程是硬伤 |
| 直接写别的会话的收件 socket | 文档只描述了脚本往自己会话的 socket 发，消息行的格式没有公开【未核实】 |
| Channels | 研究预览功能，会话启动时要加 `--channels`，自建的 channel 不在官方允许名单里【文档】 |
| Agent Teams | 队友挂在一个领队会话下面，是单个会话内部的团队机制，和“岗位之间靠独立会话”不符 |
| Claude Code 的 `Monitor` 工具 | 由模型调用，会话转后台或重启时会停【文档】 |
| `inotify` | Python 标准库里没有绑定，要么用 ctypes 要么装 `inotify-tools`；每秒扫几个目录的开销可以忽略，所以用轮询 |
| 标准库的 `mailbox.Maildir` 和 RFC 5322 格式 | 读信的是智能体不是邮件客户端，信上要挂领取人、确认时间、任务状态这些结构化字段，JSON 更直接。只借用了 Maildir 的目录约定（`tmp → new → cur`，再加一个 `done`） |
| Orca 任务 DAG（`task-create --deps`） | 需求里的拆分是各岗位会话自己的判断，靠信件往来，没有要求全局 DAG |

### 1.3 对需求里几处歧义的处理

- “登录册”和“登记册”按同一个东西处理：登记册，记录每个会话属于哪个岗位、是否有效。
- `hr`（人事）是第六个固有岗位，由脚本自动执行，有邮箱，不占模型会话。
- “只有有效会话的岗位才接受投递”与“来新任务时自动拉起”同时成立：信总是先进岗位邮箱（邮箱属于岗位，不属于会话）；投递员跳过退役的会话，没有有效会话时新建一个再投。“不补新会话”指退役那一刻不主动补，等信来了才补。
- `supervisor`（主管）一条里的“领取完成会话以后”按“领取任务以后”理解。
- “转为后台会话”指 Claude Code 的后台会话：由 supervisor 进程托管、出现在 `claude agents` 里、关掉终端也继续运行。

## 2. 上下文占用与退役

### 2.1 占用怎么算

hook 输入里有 `transcript_path`。转录文件每条 assistant 记录带 `message.usage`，其中 `input_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens` 三项之和就是这次请求带上的上下文大小【实测，读的是开发时那个会话自己的转录】。取最后一条主对话记录（跳过 `isSidechain`），除以分母得到占用率。实现在 `lib/asterism/lifecycle.py`。

### 2.2 80% 的分母

分母是“自动压缩窗口”，不是模型的上下文窗口。两者可以差很远：原生 1M 窗口的模型默认的自动压缩窗口是 400K，实际在约 367K 时压缩【文档：model-config】。拿 1M 做分母的话 80% 是 800K，会话永远到不了，规则形同虚设。状态栏的 `used_percentage` 从 v2.1.336 起也是相对自动压缩窗口算的【文档】。

hook 输入只给模型窗口（`context_window.context_window_size`，v2.1.345 起【文档】），不给自动压缩窗口。所以分母按下面的顺序取，前一条有值就不看后面的：

1. `.asterism/config.json` 里显式写的 `context_limit_tokens`。
2. 环境变量 `CLAUDE_CODE_AUTO_COMPACT_WINDOW`（用户自己设了自动压缩窗口时）【文档】。支持 `400k`、`1m` 这样的写法。
3. hook 输入里的模型窗口不小于 1M 时取 400K，否则取模型窗口。这一步是按文档里的默认值推的，用户用 `/autocompact` 改过窗口时会不准，需要走第 1 条。

三条都取不到值时算不出占用率，这一轮不触发按占用退役（压缩仍然会触发）。

### 2.3 可选的状态栏辅助

`asterism statusline` 可以接进用户自己的状态栏：它把官方算好的 `used_percentage` 按会话记到 `.asterism/run/ctx-<会话>.json`，hook 在 600 秒内优先用这个数。没有把它当默认来源，是因为 `statusLine` 只能配在用户或项目的 settings 里，插件不能提供【文档】，而且用户可能已经配了自己的状态栏。

### 2.4 退役规则

- 岗位会话的占用到 `retire_pct`（默认 80），或者发生过压缩（`PreCompact` hook，或 `SessionStart` 的 `source: "compact"`），标记为待退役。待退役的会话不接新信，做完名下的任务后退役并关闭。
- 退役后不补人。该岗位来了新任务再新建会话。
- 驻守的会话照样退役。驻守只保证“任务结束后不关”，并且记在岗位上而不是会话上：驻守的会话退役后，这个岗位下一个新建的会话接着驻守。
- `assistant` 不退役。它是用户正在对话的会话，换掉的代价由用户承担，所以走官方的自动压缩，再靠 hook 把上下文补回来（见第 5 节）。
- 被用户重新打开的已退役会话仍然算退役。

### 2.5 为什么岗位会话要退役，而不是任由它压缩

需求里提出 80% 规则，是担心压缩导致任务偏移和计费增加。查到的事实：

| 事实 | 来源 |
| --- | --- |
| 每次请求都带上整段对话，缓存命中时按基础输入价的 0.1 倍计 | 【文档】costs |
| 缓存有寿命：订阅且在套餐额度内时主对话是 1 小时，其余情况是 5 分钟。过期后的第一次请求，整段上下文按缓存写入价重算（5 分钟档 1.25 倍，1 小时档 2 倍） | 【文档】prompt-caching |
| 缓存在服务端，只看前缀内容和间隔时间，不看进程死活。进程一直开着和关了再 `--resume` 在计费上一样 | 【文档】prompt-caching |
| 压缩本身是一次单独的摘要请求，缓存还热时很便宜；压缩之后历史变短，后续每次请求都更便宜 | 【文档】prompt-caching、model-config |
| 压缩把历史换成摘要，“对话早期的详细指令可能丢失”；hook 之前注入的上下文会和对话一起被摘要掉 | 【文档】how-claude-code-works、context-window |
| 官方提供了两个补救入口：`PreCompact` hook 的 stdout 作为摘要的指导语；`SessionStart`（`compact` 来源）在压缩后运行，输出加进新上下文 | 【文档】hooks、context-window |
| 偏移有多严重，官方文档没有量化数据 | 【未核实】 |

由此得到的判断：

- 压缩不会让计费增加，真正费钱的是上下文大，以及隔了很久再唤醒一个大上下文的会话。
- 任务偏移只针对“只存在于对话里的指令”。Asterism 把任务内容放在信件里、岗位职责放在岗位表里，都在对话之外，压缩后可以原样补回去。
- 即便如此，岗位会话换人的成本很低（任务都在信里），而小上下文每次请求都更省，所以退役在计费上是净收益，对偏移也是一层不依赖“压缩后补回”效果的保险。

## 3. 投递

### 3.1 空闲的定义

需求没有定义“空闲”。这里分两层：

- 进程层面：一轮对话结束、在等输入。由 hook 记账（`UserPromptSubmit` 记忙，`Stop` 记闲，`SessionEnd` 记关闭）。进程是否还在，由 `asterism hr sync`（监视器每 30 秒也会做一次）用 `claude agents --json` 和进程号核对。
- 任务层面：名下没有“已领取但还没回信”的任务。一个 `lead` 在等 `staff` 回信时，进程是闲的，但手上有活。

### 3.2 投递员挑会话的顺序

实现在 `lib/asterism/courier.py` 的 `_pick`。退役和待退役的会话不接新信。对每封信依次判断：

1. 信上指明了会话（回信指向发出原任务的那个会话），而且它没退役：给它。它才有上下文。它被 `/clear` 接替过的话，沿着接替链找到现在的会话。
2. 本岗位有进程空闲、名下也没有未结任务的会话：给它。
3. 本岗位有已关闭但没退役的会话，并且岗位的 Reuse 列是 `resume`，或者这封信不是任务信：恢复最近关闭的那个。
4. 运行中的会话数没到 Max sessions 列的上限：新建一个。
5. 到了上限：给名下任务最少的进程空闲会话。
6. 都没有：留在邮箱里，下次再挑。

`assistant` 岗位例外：它的会话由用户自己打开，脚本不会替它新建。信给最近活动的那个 `assistant` 会话，没有就等。

`hr` 岗位的信不投给会话，由脚本当场处理并回信。每一遍投递先处理由脚本执行的岗位，这样它们的回信能在同一遍里送出去。

### 3.3 把信送进会话

1. 会话一轮结束时还有信：`Stop` hook 返回 `decision: "block"` 加 `reason`，会话带着信的内容继续干活【文档】。
2. 会话空闲时来信：`asyncRewake: true` 的命令型 hook 在后台运行，以退出码 2 结束时唤醒空闲会话，stderr 的内容交给模型【文档】。每个会话在 `SessionStart` 和 `Stop` 时挂一个等信进程（`asterism hook wait-mail`），它盯着指派给本会话的信，有信就领取、写到 stderr、以 2 退出。实际唤醒效果【未核实】。
3. 等信进程不在了，或者会话进程已经停了：后台会话和 tmux 会话用“停掉再带着信恢复”（`claude stop` 再 `claude --resume <会话ID> --bg "<信>"`，文档写明停止后的会话在同一 ID 下继续）；Orca 标签页里的会话用 `orca orchestration send --to <终端句柄>`，这是 Orca 规定的给别的智能体发消息的方式。都【未核实】。

任何一条路都不往终端里敲键。

### 3.4 至少一次

- 信被领取后进入 `cur`。会话这一轮结束时自动确认；也可以用 `asterism mail ack` 手动确认。
- 已送出但超过 `ack_timeout_seconds`（默认 300）没确认、而且领取它的会话已经不在忙的信，会被放回待投递。这一步由监视器做，没开监视器时要手动运行 `asterism monitor once`。
- 一封信投递满 `max_attempts`（默认 3）次仍没确认，就标记为 `stuck`、停止重投，并由 `hr` 给发信岗位发一封通知。
- 任务信确认后留在 `cur`，直到被回复才进 `done`；回信和通知确认后直接进 `done`。

### 3.5 任务结束就关闭，续用还是新建按岗位定

名下没有未结任务、又没被指派驻守的会话，在一轮结束时关闭（对话保留，可以恢复）。还在等下级回信的会话不算任务结束。选“关闭”而不是“留着空闲”的依据：

| 维度 | 留着空闲 | 关闭，新任务恢复原会话 | 关闭，新任务新建会话 |
| --- | --- | --- | --- |
| 同时存在的进程 | 所有没退役的会话，只增不减 | 只有在干活或在等回信的会话 | 同左 |
| 内存 | 每个空闲会话约 0.3 GB【实测：6 个样本 220 到 290 MB，另有 35 到 90 MB 的子进程】 | 空闲时为零 | 同左 |
| Orca 标签页 | 越积越多 | 任务结束就关掉 | 同左 |
| 空闲时花额度 | 有（会话回顾、空闲压缩等【文档】），其中空闲压缩还会触发退役 | 没有 | 没有 |
| 隔久了再来任务的计费 | 整段旧上下文按写入价重算 | 和留着完全一样 | 只有新会话的开销 |
| 保留之前任务的记忆 | 保留 | 保留 | 不保留，靠信件和项目文档 |

真正影响费用的不是进程关不关，而是新任务续用旧对话还是新开对话，所以岗位表有一列 Reuse：

- `resume`：新任务优先恢复本岗位没退役的会话。`manager`、`supervisor`、`lead` 是协调岗位，前后任务有连续性，默认 `resume`。
- `new`：每个新任务开新会话，旧会话只在收到它自己那个任务的回信或追问时才恢复。`staff` 默认 `new`：`claude --bg` 的会话改文件前会进自己的 git worktree【文档】，续用它去做另一个功能，会接着在上一个功能的 worktree 和分支里改。

### 3.6 谁能给谁发信

只有岗位表里的直接上下级之间可以发信。例外：回信、发给 `hr` 或 `hr` 发出的信、显式加 `--force`。

## 4. 会话的拉起与身份

### 4.1 三种打开方式

| 启动器 | 拉起 | 关闭 |
| --- | --- | --- |
| `claude-bg` | `claude --bg ...` | `claude stop <ID>` |
| `orca-tab` | `orca terminal create --worktree path:<项目> --title <岗位> --command "<claude 命令行>" --json` | `orca terminal close --terminal <句柄>` |
| `tmux` | `tmux new-window` 或 `new-session` | `tmux kill-window` 或 `kill-session` |

选哪个：岗位表的 Launcher 列优先，其次是配置里的 `launcher`，都是 `auto` 时看环境——在 Orca 里（有 `ORCA_TERMINAL_HANDLE` 或 `ORCA_WORKTREE_ID`）用 `orca-tab`，否则用 `claude-bg`。

没有用 `orca agent launch`：它不能传 `--session-id`、`--plugin-dir` 这些参数。

### 4.2 会话怎么知道自己是哪个岗位

同时走三条路，有一条通就行：

1. 预先生成 UUID，登记到登记册，再用 `--session-id <UUID>` 启动。hook 拿到会话 ID 后查登记册。`--session-id` 与 `--bg` 合用的效果【未核实】。
2. 用 `--settings <文件>` 的 `env` 块传 `ASTERISM_ROOT`、`ASTERISM_POSITION`、`ASTERISM_SESSION`。`claude --bg` 只保证带上 `PATH` 和云厂商相关变量【文档】，随手 export 的环境变量不一定能进后台会话，而 `--settings` 的 `env` 块有文档保证。
3. 会话名 `<岗位>-<ID 前 8 位>`，给人看。

`--settings` 能否写多次文档没说【未核实】，所以脚本把 `.asterism/claude-settings.json` 和身份信息合并成一份 `.asterism/run/settings-<会话>.json` 再传。

### 4.3 状态目录靠绝对路径找

`claude --bg` 拉起的会话在动文件前会自己进入 `.claude/worktrees/` 下的独立 git worktree【文档】，当前目录会变。所以状态目录不靠当前目录去找，而是用环境变量 `ASTERISM_ROOT` 指向项目根；没有这个变量时才从当前目录往上找 `POSITIONS.md`。进了 worktree 之后 `ASTERISM_ROOT` 是否仍然有效【未核实】。

### 4.4 谁是 assistant

由脚本拉起的会话带着岗位标记。没有岗位标记、又在放了岗位表的项目里加载了本插件的会话，就是 `assistant`。同一项目里用户开了多个会话时，它们都是 `assistant` 岗位的会话，回信各回各的。项目里没有岗位表时，所有 hook 什么都不做。

### 4.5 hook 命令用 exec 形式

`hooks/hooks.json` 里的 7 条命令都写成 exec 形式：`"command"` 只放可执行文件 `${CLAUDE_PLUGIN_ROOT}/bin/asterism`，参数放在 `"args"` 里。

- exec 形式下 Claude Code 直接拉起可执行文件，不经过 shell；`${CLAUDE_PLUGIN_ROOT}` 作为普通字符串代入 `command` 和每个 `args` 元素，每个元素就是一个参数，插件装在带空格的路径下也不会被拆开。文档建议凡是引用路径占位符的 hook 优先用 exec 形式；shell 形式要给每处占位符加双引号【文档：hooks 的 Exec form and shell form】。
- Claude Code 2.1.352 支持这种写法：它的 `claude plugin validate` 给出的修法里就有 exec 形式，二进制里 hook 配置的字段说明含有 `args`（“Argument list for exec form”），改完后校验器不再对这 7 条 hook 报警告【实测】。
- exec 形式没有 shell 兜底，`bin/asterism` 必须有可执行位（Git 里记录的是 100755）。
- 测试里按 exec 形式的语义（不经 shell、逐个参数传入）从一个带空格的插件路径运行了全部 7 条 hook【实测】。真实会话里由 Claude Code 调用这些 hook 的表现【未核实】。

## 5. assistant：转后台与交接

### 5.1 检查是不是后台会话

两个依据：后台会话的环境里有 `CLAUDE_JOB_DIR`【文档】，交互会话里没有【实测】；`claude agents --json` 每条有 `kind: interactive|background` 和 `sessionId`【文档 + 实测】。`asterism assistant status` 两个都看。

### 5.2 转后台只走官方途径

1. 用户在输入框里敲一次 `/bg`（即 `/background`）。
2. 退出当前会话后运行 `asterism assistant resume-bg <会话ID>`，即 `claude --resume <会话ID> --bg`。
3. 用 `asterism assistant start` 启动：`assistant` 一开始就是后台会话（`claude --bg`），再 `claude attach` 接入。

后两条的实际效果【未核实】。`claude --bg --resume <会话ID>` 不能用来把正在运行的自己转后台：会话还在运行时它会另起一个副本【文档】。

### 5.3 为什么不往终端里敲键

会话没有自己执行斜杠命令的接口，别的会话发来的 `/compact` 之类也只当普通文本【文档】。脚本要“自动”执行 `/bg` 和 `/clear`，唯一的办法是往自己的终端里敲键（在 Orca 里是 `orca terminal send`，在 tmux 里是 `tmux send-keys`）。Asterism 不做这件事，理由：

- `assistant` 到上下文上限时，官方的自动压缩会处理，不需要靠 `/clear` 换一个新会话。压缩在计费上不是问题，任务偏移可以用官方的 hook 入口补回来（见 2.5）。
- `/bg` 之后 Orca 标签页会回到 shell，还得再敲一次 `claude attach`，链条长而且脆。
- Orca 的文档要求不要往别的智能体的输入框里敲字。对“自己的窗格”虽然允许，但这是在官方接口的边缘做事。
- 这条路径在开发期间无法实测。

这是和用户确认过的决定。相应地，“把自己转为后台会话”拆成两个脚本：`asterism assistant status|background` 检查并告诉用户该走哪条官方途径；`asterism assistant start` 让 `assistant` 直接以后台会话启动。

### 5.4 到上限时的交接

| 环节 | 机制 |
| --- | --- |
| 自动准备 | `Stop` hook 发现 `assistant` 的占用超过阈值时，让它把交接内容写进 `.asterism/handoff/assistant.md`（每个会话只提示一次） |
| 压缩前 | `PreCompact` hook 的 stdout 告诉摘要要保留岗位身份、未结任务的信件编号和交接内容 |
| 压缩后 | `SessionStart`（`compact` 来源）重新注入岗位说明、名下未结任务的清单和交接内容 |
| 用户敲 `/clear` 后 | `SessionStart`（`clear` 来源）在同一进程里触发，注入交接内容；新会话接过旧会话的岗位和名下的任务，旧会话记为退役 |

压缩后补回的内容对防止偏移的实际效果【未核实】。

## 6. 权限配置

无人值守的会话遇到权限确认会停在 `blocked` 状态等人【文档】，整条链就停了。处理办法：

- 项目级专用配置 `.asterism/claude-settings.json`，所有由 Asterism 拉起的岗位会话用 `--settings` 带上。它可以提交进仓库。
- 默认内容不改变权限模式，只放行工作流自己的命令（`Bash(asterism *)`），效果就是保留默认的会话权限。当前版本在终端里的内置默认模式是 `auto`【文档：permission-modes，v2.1.283 起】。
- 用户想统一调整时只改这一个文件，比如加 `permissions.defaultMode` 或 `permissions.denyInsteadOfPrompting`。
- 岗位表的 Permission mode 列可以按岗位覆盖，转成 `--permission-mode`，优先级最高。
- 不改项目的 `.claude/settings.json`。
- `asterism hr sync` 发现会话卡在权限确认上时，给它的上级岗位发一封通知。

选专用文件而不是 `.claude/settings.json` 的理由【文档：settings、permissions】：

- `.claude/settings.json` 对在这个项目里开的所有会话生效，包括用户自己平时开的，提交之后还包括协作者；专用文件只影响 Asterism 拉起的岗位会话。
- `auto`、`bypassPermissions` 写在项目的 `.claude/settings.json` 里不生效，`denyInsteadOfPrompting` 也不能由仓库设置；这些都可以通过 `--settings` 设置。`denyInsteadOfPrompting` 让本来要弹确认的调用直接被拒绝、会话继续往下走，正是无人值守会话需要的行为。
- 项目已有 `.claude/settings.json` 时要合并，有改坏用户配置的风险。

优先级从高到低：组织托管配置，`--settings`，`.claude/settings.local.json`，`.claude/settings.json`，`~/.claude/settings.json`。`--permission-mode` 参数高于所有 settings。

## 7. MCP server

`asterism mcp` 是可选件，默认不启用。

- 值得提供：受限模式的会话没有 Bash 工具，只能靠 MCP 用邮箱；工具带参数结构，比拼命令行不容易出错；其他支持 MCP 的智能体可以复用同一套工具。
- 不默认启用：每个会话要多一个常驻子进程；MCP 子进程拿到的 `CLAUDE_CODE_SESSION_ID` 是启动时的值，`/clear` 之后不更新【文档】，而 Bash 里每次调用拿到的都是最新值。所以命令行是主接口，MCP 是它的薄包装。
- 实现：标准库手写的 JSON-RPC over stdio，只实现 `initialize`、`tools/list`、`tools/call`、`ping`。
- 拉起岗位会话时，脚本现生成一份用绝对路径的 `.asterism/run/mcp-config.json` 再用 `--mcp-config` 传入。`${CLAUDE_PLUGIN_ROOT}` 在独立的 `--mcp-config` 文件里是否展开【未核实】，所以不依赖它；`mcp/asterism.mcp.json` 只是带占位路径的示例。

## 8. 技术选型

| 项 | 选择 | 理由 |
| --- | --- | --- |
| 语言 | Python 3，只用标准库，按 3.9 的语法写 | Fedora 和 RHEL 系默认都有 `python3`；JSON、文件锁、子进程、单元测试都在标准库里。bash 写带状态的逻辑容易出错，Go 和 Rust 要编译 |
| 岗位表格式 | Markdown 表格 | 既是给人和智能体读的文档，又能按行解析。YAML 在标准库里没有解析器，`tomllib` 要 Python 3.11 以上 |
| 入口 | `bin/asterism`（bash 包装） | 插件的 `bin/` 目录在插件启用时进入 Bash 工具的 `PATH`【文档】，会话里可以直接敲 `asterism`。claude.ai 不接受带 `bin/` 的插件，目前不打算发布到那里 |
| 状态存放 | 目标项目根目录下的 `.asterism/` | 岗位表是项目级的，状态跟着项目走。目录里自带 `.gitignore`，忽略运行时状态，两个配置文件可以提交 |
| 并发控制 | 邮箱靠原子改名；登记册靠 `fcntl.flock` 加原子替换 | JSON 文件能让人和智能体直接打开看，更符合登记册的用途 |
| 监视器 | 轮询循环；托管方式只给 systemd 用户单元模板，不自动安装 | 监视器不是必需的：发信时会就地路由一次，各会话的 hook 也会顺手扫一遍，监视器只是让会话崩溃后的重投更及时 |
| 安装方式 | `claude --plugin-dir <路径>` 按会话加载 | 不需要安装任何东西。`--plugin-dir` 在 `/bg` 时会带过去【文档】，脚本拉起岗位会话时也传这个参数 |
| 测试 | 标准库 `unittest`，`claude`、`orca`、`tmux` 用假的可执行文件代替 | 不拉起任何真实会话 |

## 9. 未核实清单

下面这些都要真实会话才能验证。开发期间没有拉起过真实会话，只用替身测了“脚本发出了正确的命令、状态流转正确”。

1. `claude --bg --session-id <UUID>` 是否接受预先指定的会话 ID。
2. `--settings` 里的 `env` 是否真的进入后台会话的 hook 和 Bash 环境。实现同时靠预登记的会话 ID 识别岗位，两条路有一条通就行。
3. `asyncRewake` hook 以退出码 2 唤醒空闲会话的实际表现，以及 `timeout: 3600` 是否被接受。失效时空闲会话收不到信，由“停掉再恢复”或 `orca orchestration send` 兜底，而这两条本身也未核实。
4. `claude stop` 之后 `claude --resume <会话ID> --bg "<提示>"` 是否在同一 ID 下继续。
5. `Stop` hook 里起的脱离进程能否在会话被关掉后存活并完成关闭。
6. `orca terminal create --command` 起的会话是否被 Orca 识别为智能体，`orca orchestration send --to <终端句柄>` 能否唤醒它。
7. `claude --bg` 的会话进入独立 worktree 之后，`ASTERISM_ROOT` 是否仍然指向主项目。
8. 压缩后由 `SessionStart`（`compact` 来源）补回的内容对防止任务偏移的实际效果。
9. exec 形式的 hook 在真实会话里被 Claude Code 调用的表现。校验器接受这种写法，测试也模拟过调用，但没有在真实会话里触发过。
10. `/bg` 之后会话 ID 是否变化。实现按“可能变”处理：新会话登记为 `assistant` 岗位的又一个会话。
11. Python 3.9 到 3.12 以及 3.14 上的运行情况。全部测试在 3.13.18 和 3.15.3 上各跑过一遍并通过；其余版本只用 `ast.parse(feature_version=(3, 9))` 做过语法解析。
12. Orca worker 嵌套层数的具体上限（只影响 1.2 的论证，不影响实现）。

## 10. 没有实现的部分

- 往终端敲键执行 `/bg` 和 `/clear`：决定不做，见 5.3。
- `inotify`：用轮询代替，见 1.2。
- systemd 单元的安装和启用：只给模板 `systemd/asterism-monitor@.service`。
- Codex 等其他智能体作为岗位会话的运行时：需求没有要求。
- 发布到 claude.ai：`bin/` 目录在那里不被接受，也没有准备图标。目前不打算发布到那里。
- `plugin.json` 没有声明 `network.hosts`。插件自己不访问任何网络主机；`claude plugin validate` 会提示这一项没有声明，不影响校验结果。
