# Asterism 设计说明

[English](design.md) | **简体中文**

本文说明 Asterism 为什么这样实现：采用了哪些现成机制、放弃了哪些、几处推断顺序是怎么定的，以及哪些行为还没有在真实会话里验证过。代码注释和 README 里提到“见设计说明”的地方都指向这里。

写作时的环境：Fedora 45（Linux x86_64）、Claude Code 2.1.352、Orca 1.4.326、GitHub CLI 2.104.0。

结论的来源分三类，文中用标记注明：

| 标记 | 含义 |
| --- | --- |
| 【实测】 | 在开发机上用只读命令或自动化测试亲自看到的结果 |
| 【文档】 | Claude Code 官方文档 `code.claude.com/docs`（2026-12-29 查阅；hooks、权限、settings 和 agent view 这几页在 2026-12-30 又查过一遍）或命令的 `--help` 原文 |
| 【未核实】 | 文档没写清，或者要拉起真实会话才能确认。开发期间没有拉起过真实会话，这些路径只用替身测过 |

“会话真的被拉起、被唤醒、被关闭之后的表现”已于 2026-12-31 用真实会话验证过；结果、发现的缺陷和仍未核实的部分见第 9 节。那些缺陷此后已在代码里修复。修复是用替身测试的，替身的行为与实测到的 Claude Code 一致，并在 2026-12-31 用真实会话重新验证过（见 9.1）。那次重新验证里发现的问题（9.2 的 N1 到 N5）此后也已在代码里修复，岗位会话也改成了不需要任何人介入：启动失败会一直重试，换一个启动器顶上，遇到权限提示时拒绝而不是等着，监视器自己启动（见 3.5、3.7、3.8、第 6 节）。这些改动只用替身测试过，还没有一项用真实会话跑过。

在那之后，`assistant` 改成了用户不必再为它敲 `/bg` 和 `/clear`（见第 5 节）。这部分是一边用真实会话试一边做的：每条新路径都在 2026-12-31 至少跑过一次，看到的结果和仍未核实的部分见 9.3。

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
| Orca orchestration（`orchestration send`、worker 树） | 信按 Run、Dispatch、终端句柄寻址，没有“岗位”这一层，“发到 `manager` 邮箱、由投递员挑一个空闲会话”的映射无论如何要自己做。Orca 1.4.326 自带的指南没有写 worker 再起 worker 的层数上限，这里的论证也不需要它：worker 树绑定在一个 Run 上，并且要求 Orca 开着。Orca 在需求里是可选的打开方式，主干不应该在 Orca 没开时就不能用 |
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
- `assistant` 不像岗位会话那样退役：用户在和它对话，所以这个岗位每一刻都得有会话担任。到上限时怎么办，看它运行在哪里（见第 5 节）。作为后台会话，它把岗位移交给一个上下文全新的后台会话，这和 80% 规则对岗位会话做的取舍是同一个（见 2.5），接入着的用户由 `asterism assistant start` 带过去。在用户自己打开的终端里，它留在原地，走 Claude Code 自己的压缩，再靠 hook 把上下文补回来。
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

- 进程层面：一轮对话结束、在等输入。由 hook 记账（`UserPromptSubmit` 记忙，`Stop` 记闲，`SessionEnd` 记关闭）。脚本带着提示拉起或恢复的会话从一开始就是忙的，`SessionStart` 不去改它（0.4.0 版里它会有一瞬间被登记成空闲，见 N5）。进程是否还在，由 `asterism hr sync`（监视器每 30 秒也会做一次）用 `claude agents --json` 和进程号核对。
- 任务层面：名下没有“已领取但还没回信”的任务。一个 `lead` 在等 `staff` 回信时，进程是闲的，但手上有活。

### 3.2 投递员挑会话的顺序

实现在 `lib/asterism/courier.py` 的 `_pick`。退役和待退役的会话不接新信。对每封信依次判断：

1. 信上指明了会话（回信指向发出原任务的那个会话），而且它没退役：给它。它才有上下文。那个会话现在换了 ID 的话（后台会话拿到了真实 ID、`/clear` 之后的会话、Claude Code 另起的副本，见 4.2），按登记册找到现在占着那个位置的会话。
2. 本岗位有进程空闲、名下也没有未结任务的会话：给它。
3. 本岗位有已关闭但没退役的会话，并且岗位的 Reuse 列是 `resume`，或者这封信不是任务信：恢复最近关闭的那个。正在关闭（`closing`，见 3.5）的会话在这里也算：最近的那个正好是它时，信等它关完那一会儿，关完立刻投递。
4. 有进程的会话（正在启动、运行中或正在关闭）数量没到 Max sessions 列的上限：新建一个。
5. 到了上限：给名下任务最少的进程空闲会话。
6. 都没有：留在邮箱里，下次再挑。

第 3、4 步要启动进程。岗位因为启动失败而被暂停时（见 3.7）跳过这两步，信先等着。

`assistant` 岗位例外。它的会话是用户的：用户自己打开的那个，或者 `asterism assistant start` 运行的那个后台会话。脚本从不单为一封信去新建会话。信给正在运行的、最近活动的那个 `assistant` 会话。没有在运行的会话时，如果有一个进程已经不在的后台 `assistant` 会话，就带着信把它恢复（见 3.3）；否则信等着。正在把岗位移交出去的会话不再收信，接管的会话启动时拿到这些信（见 5.4）。

`hr` 岗位的信不投给会话，由脚本当场处理并回信。每一遍投递先处理由脚本执行的岗位，这样它们的回信能在同一遍里送出去。

**在等的信。** 每一遍投递都会报告没能投出去的信和原因：岗位因为启动失败而暂停、到了会话上限、它的会话正在关闭或者还没停下来，或者（对 `assistant`）这个岗位没有打开的会话。写进日志的只有等待开始时和原因变化时，不是每一遍都写。监视器每两秒跑一遍，0.4.0 版每一遍都写一行，而且给 `assistant` 写的原因是会话上限，其实是根本没有登记 `assistant` 会话（N2）。每封信在等什么，两遍之间记在 `.asterism/run/waits.json` 里。

### 3.3 把信送进会话

1. 会话一轮结束时还有信：`Stop` hook 返回 `decision: "block"` 加 `reason`，会话带着信的内容继续干活【文档】。hook 是在投递员的锁里找这些信的（见 3.5）。
2. 会话空闲时来信：`asyncRewake: true` 的命令型 hook 在后台运行，以退出码 2 结束时唤醒空闲会话，stderr 的内容交给模型【文档】。每个会话在 `SessionStart` 和 `Stop` 时挂一个等信进程（`asterism hook wait-mail`），它盯着指派给本会话的信，有信就在投递员的锁里领取、写到 stderr、以 2 退出。对后台会话，唤醒是成立的【实测，第 9 节第 3 条】。`SessionStart` 时等信进程和登记会话的那个 hook 同时运行，所以它最多等 15 秒让登记完成，而不是直接放弃。被停掉又回来的会话也包括在内：它的 `SessionStart` 运行之前，登记册里还写着 `closed`，0.5.0 版里等信进程这时会马上退出（见 9.3）。等信进程那条 hook 的 `timeout` 是 86400 秒，也就是一天，等信进程自己会稍早一点结束（`wait_max_seconds`）；文档没有给这个值规定上限【文档：hooks】，这个值也确实被接受了【实测，第 27 条】。0.5.0 及以前是一小时，过了一小时空闲的会话就没有等信进程了。
3. 等信进程不在了，或者会话进程已经停了：
   - 后台会话：停掉再带着信恢复，即 `claude stop <短 ID>`，再 `claude --bg --resume <会话ID> "<信>"`，不带别的参数。不带参数时 Claude Code 在原 ID 下继续这个会话，沿用它首次启动时保存的选项；带任何参数都会另起一个新 ID 的副本【实测，第 9 节第 4 条】。停止失败而进程还在时不恢复，因为恢复一个还在运行的会话同样会另起副本【文档：`claude --help`】。停止成功之后，恢复最多等十秒，直到 `claude agents --json` 不再把这个会话列为有进程；还列着的时候不恢复，会话保持运行中。
   - tmux 会话：杀掉窗口，在新窗口里带着原来的参数恢复（交互会话没有保存的选项）。
   - `orca-tab` 启动器开出的标签页里的会话：`orca orchestration send --to <终端句柄>`，这是 Orca 规定的给别的智能体发消息的方式【实测，第 6 条】。句柄用的是 `orca terminal create` 返回给启动器的那个，从不取环境里的。之后 Orca 会让会话运行 `orca-ide orchestration check`，为 Orca 标签页里的会话生成的 settings 文件正好放行这一条命令（见第 6 节）。
   - 作为后台会话的 `assistant`：和别的后台会话一样，停掉再不带参数恢复，而且只在它空闲时这样做。它是用户对话的会话，所以多了两点。停掉之前先给它标上 `waking`：`asterism assistant start` 里的 `claude attach` 在会话停下时返回，包装进程读到这个标记，就等会话的 `SessionStart`，然后重新接入，用户什么都不用敲就留在这个会话上【实测，第 28 条】。另外，正在把岗位移交出去的会话不去动它（见 5.4）。等信进程能活一天，所以这条路只在等信进程意外没了的时候才用得上。
   - 在用户自己打开的终端里的 `assistant`：通过 Orca 唤醒，而且只在这个终端确定是它自己的时候（见 4.4）：先用 `orca terminal show` 确认终端，紧接着 `orca orchestration send --to <句柄>`【实测，第 29 条】。之后 Orca 会往这个终端里敲入它的检查命令。这条命令放不放行，按会话自己的权限模式来；`assistant` 照常弹提示（见 6.2）。
   - 在其他终端里，用户自己打开的会话不由脚本唤醒。它的信等它的等信进程，或者等用户下一次说话。（0.3.0 版会往这种会话环境里的 `ORCA_TERMINAL_HANDLE` 发消息。后台会话的这个变量是从别的无关终端继承来的，消息可能发到别人的终端上：见 D3。0.4.0 到 0.5.0 版里，用户打开的会话一律不唤醒。）

   “停掉再不带参数恢复”这条路在重新验证里出现过一次，会话 ID 没变【实测，见 9.1】，后来在 `assistant` 身上又出现过一次【实测，第 28 条】。等列表那一步是第一次之后加的，【未核实】。

任何一条路都不往终端里敲键。用 `orca orchestration send` 时，敲入检查命令的是 Orca 自己，这是它规定的联系智能体的方式。

**绝不恢复还在运行的会话。** 对还在运行的会话执行 `claude --bg --resume` 会另起副本【文档：`claude --help`】。所以每次恢复之前，投递员都先读 `claude agents --json`：只有会话的进程还活着时，它那一行才有 `pid`【文档：agent-view】。被列为有活进程的会话不恢复，它的信先等着，下一遍再试。这不算启动失败，哪里都不计数（见 3.7）。它和 `closing` 状态（见 3.5）一起保证不会另起副本；万一 Claude Code 还是另起了，副本接替原会话的位置（见 4.2）。

### 3.4 至少一次

- 信被领取后进入 `cur`。会话这一轮结束时自动确认；也可以用 `asterism mail ack` 手动确认。
- 已送出但超过 `ack_timeout_seconds`（默认 300）没确认、而且领取它的会话已经不在忙的信，会被放回待投递。这一步由监视器做，有这样的信时监视器会自动启动（见 3.8）。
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

**从一轮结束到关闭之间。** 关闭不能在 `Stop` hook 里面做：hook 得先返回，所以由一个分离出去的进程在 `close_delay_seconds`（默认 2 秒）之后停掉会话。这段时间里会话的状态是 `closing`：它的进程还在，所以还不是 `closed`。0.4.0 版当场就把它标成 `closed`，这段时间里到达的信会让投递员去恢复一个还在运行的会话，排定的关闭也不检查会话是不是又被启用了（N1）。现在有三条规则；实现在 `lib/asterism/hooks.py` 的 `stop`，`courier.py` 的 `_pick` 和 `_deliver`，`launchers.py` 的 `do_close`，以及 `registry.py` 的 `mark_closing`、`take_up`、`still_closing`。

- 投递员不给 `closing` 的会话投信，不恢复它，也不唤醒它。本该给它的信先等着。它仍然占着 Max sessions 的名额，因为它的进程还在。Reuse 是 `new` 的岗位来了新任务就直接开新会话，不用等这次关闭。
- `Stop` hook 在投递员的锁里做决定。信要么在这一刻之前就指派给了这个会话，那么 hook 领取它，会话继续干活；要么在这一刻之后，那时投递员看到的已经是 `closing`。会话的等信进程也在同一把锁里领取，并把会话标成忙，hook 不会关闭一个忙着的会话。
- 排定的关闭带着它所属那次决定的编号（`close_id`）。它在登记册的锁里确认会话仍然是为这一次决定而 `closing`，否则什么都不停。这段时间里有提示送到会话（`UserPromptSubmit`），会话就重新变成 `live`，那次关闭便不碰它；它的回合再次结束时会排定一次新的关闭，之前那次作废。

关闭之后，不管结果如何，同一个进程会跑一遍投递，所以等着的信立刻就能到某个会话手里：刚关闭又被恢复的那个、另一个，或者新建的一个。会话领取了却没有确认的信，在会话关闭时放回队列，所以不会有信留在一个已经不在的会话名下。分离进程如果没来得及关闭会话就死了，`asterism hr sync` 会在超时 30 秒之后补做这次关闭；监视器会运行它（见 3.8）。还剩一个从外部关不掉的时间窗：检查之后、`claude stop` 完成之前到达的提示，遇到的是一个正在被停掉的会话，这和任何一次停止都一样。

`closed_reason` 是会话被关闭的原因（`task finished`、`closed by script`、`process gone`）。之后 Claude Code 的 `SessionEnd` 报告进程结束时，这个原因保持不变；那份报告另存为 `end_reason`（0.4.0 版会用它覆盖原因，见 N5）。

这些交错情形都有替身测试覆盖：时间窗里到达的信、给正在关闭的会话的回信、被重新启用的会话、决定之前刚被指派的信、在 hook 旁边领取的等信进程、始终没有执行的关闭。用真实会话的话全部【未核实】。

### 3.6 谁能给谁发信

只有岗位表里的直接上下级之间可以发信。例外：回信、发给 `hr` 或 `hr` 发出的信、显式加 `--force`。

### 3.7 会话启动不了的时候

拉起和恢复都可能失败。岗位会话的启动不需要任何人介入：投递员一直重试，有用的时候换一个启动器顶上，恢复不了的会话换成新的。只有用户才能做的事（比如接受信任提示），告诉用户一次。实现在 `lib/asterism/launchers.py` 的 `spawn`、`resume`、`classify`、`note_failure`、`held_why` 和 `fallback_for`。

**这是谁的问题？** 按启动器的输出归类：

| 原因 | 靠什么认出来 | 算不算 Asterism 自身的问题 |
| --- | --- | --- |
| `workspace-not-trusted` | `claude --bg` 打印 `Workspace not trusted. Run claude in <dir> once and accept the trust prompt, then retry.`，以 1 退出【实测】 | 不算：要用户去接受信任提示 |
| `orca-workspace-unknown` | `orca terminal create` 返回错误码 `selector_not_found`【实测】 | 不算：项目得是 Orca 已知的工作区 |
| `command-not-found` | 启动器的命令不存在（退出码 127） | 不算：`asterism doctor` 会说缺什么 |
| `launcher-not-running` | `orca terminal create` 返回错误码 `runtime_unavailable`，Orca 1.4.326 的 CLI 用它表示“Orca isn't running”【读它的文件得出，没有触发过】；tmux 打印 `no server running` 或 `error connecting to`【没有触发过】 | 不算：要把 Orca 或 tmux 启动起来 |
| `never-started` | 启动器报告成功，120 秒内却没有会话出现 | 照旧记为 `session-never-started` |
| `other` | 其他情况 | 照旧记为 `spawn-failed` 或 `resume-failed`，带退出码 |

前四种是环境条件。它们不会在 `.asterism/issues/` 里留下任何记录（0.3.0 版把它们记成了 Asterism 自身的问题，见 D8）。Claude Code 仍列为有进程的会话根本不会去恢复（见 3.3）；那不算启动失败，也不在这张表里。

**换一个启动器顶上。** 其中三种条件是启动器自己的，`claude-bg` 不受影响：`orca-workspace-unknown`、`command-not-found` 和 `launcher-not-running`。为岗位选定的启动器（见 4.1）因为其中一种而失败时，同一次拉起改用 `claude-bg` 再试，会话就作为后台会话启动。

- 只说一次：每个启动器、每种原因在日志里一行 `launcher-fallback`，给 `assistant` 一封通知，之后不管有多少会话和岗位跟着这样启动。通知里写明原因和怎么消除它。
- 之后每次启动仍然先试选定的启动器，代价是一条立刻失败的命令。它恢复正常时，顶替自动结束（日志里记 `launcher-fallback-ended`）。
- `.asterism/config.json` 里的 `launcher_fallback` 默认是 `claude-bg`；设成 `none` 就关掉，岗位改为等它自己的启动器。
- 工作区未信任没有顶替：每个启动器都需要信任，而只有用户能给。顶替的启动器也失败时，计数和报告的是它的那次失败，并在旁边写明前一次的原因。
- 有人用 `asterism session spawn --launcher` 指定的启动器是他自己的选择，没有顶替。恢复也没有：会话由当初启动它的启动器恢复。

**告诉谁？** 运行命令的人当场看到原因和办法：`asterism mail send` 在 `Delivery: spawn failed` 下面打印这两项，`asterism session spawn` 失败时说的是同样的话。无人值守时，`hr` 给 `assistant` 发一封通知，因为它是面对用户的岗位：环境条件立刻通知，因为在有人处理之前重试也没用；其他情况在连续失败 `spawn_max_attempts` 次之后通知。连续失败的一轮只通知一次。

有人手工运行的启动（`asterism session spawn`、`asterism session resume`）哪里都不计数。报错他已经看到了，而他自己选的启动器说明不了岗位自己的启动器，所以既不让岗位暂停，也不发通知。0.4.0 版里一次失败的 `asterism session spawn --launcher orca-tab` 会把整个岗位拦住（N4）。

**隔多久再试？** 不是每一遍投递都试（D9），而且没有尽头。失败次数按岗位记在登记册里（`holds`）：

- 失败之后，投递员等 `spawn_retry_seconds`（默认 60 秒）才再为这个岗位启动进程；之后每连续失败一次，等待时间翻倍，翻到第 `spawn_max_attempts` 次为止（默认 5 次，也就是 16 分钟），最长不超过一小时。
- 它不会停。只要这个岗位还有信在等，就按这个间隔一直试下去。0.4.0 版在失败 `spawn_max_attempts` 次之后就停了，要等有人运行 `asterism session retry`。
- `asterism session retry <岗位>` 清掉计数并立刻投递。它只是通往下一次尝试的捷径，适合原因刚刚排除的时候；没有任何事情依赖它。
- 由脚本启动的会话走到 `SessionStart` 时计数清零。启动器报告成功还不能说明这一点。
- 岗位暂停期间，没有等信进程的运行中会话也不会为了唤醒而被停掉：恢复这一步本来就不会去试。
- 所有会话都空闲时，重试需要有一个进程来跑。那就是监视器，有信在等时它会自己启动（见 3.8）。

**恢复不了的会话。** 恢复失败的原因在会话自己、不在环境时（比如 Claude Code 已经没有那段对话了），失败也记在这个会话上。连续恢复失败 `spawn_max_attempts` 次之后，这个会话被退役，它名下的信放回队列（包括它领了还没回复的任务），岗位的计数清零，于是下一遍投递就新建一个会话。0.4.0 版的通知是请人手工把它退役。因为环境而失败的恢复不会被放弃：新建一个会话也会同样失败。

**留下什么？** 什么都不留。失败的拉起，以及会话始终没有出现的拉起，都从登记册里删掉，为它们写的 settings 文件（`.asterism/run/settings-<令牌>.json`）也一并删掉（0.4.0 版会留下这个文件，见 N3）。事件留在日志里。一次没有变成会话的拉起没有对话可恢复，留着它的登记只会让投递员对一个不存在的 ID 去试 `--resume`。为它领取的信回到队列里。恢复失败的会话仍是 `closed`。

已经不在的会话也一样。会话关闭时，它的等信进程的标记文件被删掉（等信进程是和会话一起被杀掉的，自己删不了，见 N5），状态栏辅助记下的占用记录也删掉。它的 settings 文件在会话还能恢复时保留，因为那时 Claude Code 会再读它；会话退役后删掉。`asterism hr sync` 还会清扫 `.asterism/run/` 里其他不属于任何会话的东西：早先版本留下的，或者被杀掉的会话留下的。

### 3.8 监视器不用人启动

有些事只靠时间推进：启动失败之后的下一次尝试、丢掉始终没有启动的拉起、把没确认的信放回队列、补做始终没有执行的关闭、告诉上级某个会话不动了。会话的回合结束时，它的 hook 会顺手做这些。所有会话都空闲或关闭时就没有东西在跑，0.4.0 版及以前得有人运行 `asterism monitor start` 或 `asterism monitor once`。实现在 `lib/asterism/courier.py` 的 `ensure_monitor`、`has_work` 和 `monitor_loop`。

- **有事可做时启动。** 每一遍投递之后，也就是每次 `SessionStart`、每个回合结束、每次 `asterism mail send` 之后，Asterism 都会检查是不是有这样的事而又没有监视器在跑；是的话就把监视器作为分离进程启动（`asterism monitor run --auto`）。
- **什么算有事可做：** 脚本启动的、正在启动、运行中或正在关闭的会话；正在进行的 `assistant` 岗位移交（见 5.4）；在邮箱里等着的信，前提是这个岗位的会话由脚本启动，或者这个岗位有一个带进程的会话；已经送出但还没确认的信。`assistant` 的后台会话只在启动期间和被重启期间才算：空闲时它可以一放几个小时，没有什么可盯的。有一个可以恢复的后台 `assistant` 会话时，给 `assistant` 的信算有事。`assistant` 既没有打开的会话、也没有可恢复的会话时，它的信不算：只有用户打开会话才能推进它，而那个会话的 `SessionStart` 会把信送到。
- **每个项目一个。** 监视器活着的时候一直握着 `.asterism/run/monitor.json` 的文件锁。同一时刻启动的第二个拿不到锁，悄悄退出。判断监视器是否在跑看的是这把锁，不是记录下来的进程号，所以崩溃之后被别的程序拿走的进程号不会被当成它。
- **没事了就走。** 自动启动的监视器在连续 `monitor_idle_seconds`（默认 60 秒）没事可做之后退出。用户自己启动的（`asterism monitor start`、`asterism monitor run`、systemd 单元）一直留到被停掉。
- **尊重用户的停止。** `asterism monitor stop` 停掉监视器并留下标记 `.asterism/run/monitor.stopped`。标记还在时，这个项目里没有任何东西会启动监视器；`asterism monitor start` 把它去掉。`.asterism/config.json` 里的 `monitor_autostart: false` 永久关掉自动启动，比如给监视器交由 systemd 托管的项目用。

监视器按它启动时所处的环境解析 `auto` 启动器，也就是启动它的那个会话或命令的环境（见 4.1）。由某个 hook 启动的监视器，在那个 hook 所属的会话结束之后是否还活着【未核实】；分离出去的关闭进程是活着的【实测，第 9 节第 5 条】，而监视器是用同样的方式启动的。如果它跟着那个会话一起被停掉，下一遍投递会再启动一个。

## 4. 会话的拉起与身份

### 4.1 三种打开方式

| 启动器 | 拉起 | 关闭 |
| --- | --- | --- |
| `claude-bg` | `claude --bg ...` | `claude stop <短 ID>` |
| `orca-tab` | `orca terminal create --worktree path:<项目> --title <岗位> --command "<claude 命令行>" --json` | `orca terminal close --terminal <句柄>` |
| `tmux` | `tmux new-window` 或 `new-session` | `tmux kill-window` 或 `kill-session` |

选哪个：岗位表的 Launcher 列优先，其次是配置里的 `launcher`，都是 `auto` 时看环境——在 Orca 里（有 `ORCA_TERMINAL_HANDLE` 或 `ORCA_WORKTREE_ID`）用 `orca-tab`，否则用 `claude-bg`。

后台会话从不算“在 Orca 里”，不管它的环境怎么说。后台会话的进程环境来自 Claude Code 的后台守护进程，而不是运行 `claude --bg` 的那个 shell；在开发机上，每个后台会话带的都是另一个无关终端的 Orca 标志【实测，第 9 节第 18 条】。凡是设了 `CLAUDE_JOB_DIR` 的地方（只有后台会话里有，见 5.1），Orca 标志一律不算，`auto` 就是 `claude-bg`（D5）。判断写在 `core.in_orca` 里。

`orca-tab` 启动器要求项目是 Orca 已知的工作区：对别的目录，`--worktree path:<项目>` 会以 `selector_not_found` 失败【实测，第 6 条】。见 3.7 和 12.7。

选定的启动器因为 Orca 不认识这个工作区，或者 Orca、tmux 没装或没在运行而启动不了会话时，由 `claude-bg` 顶上（见 3.7）。

没有用 `orca agent launch`：它不能传 `--session-id`、`--plugin-dir` 这些参数。

### 4.2 会话怎么知道自己是哪个岗位

脚本拉起的每个会话都有一个拉起令牌（spawn token），是在启动器运行之前生成的 UUID。从那一刻起登记册里就有这个令牌的登记（`pending`），hook 拿到会话 ID 后查登记册。

1. **交互会话**（`orca-tab`、`tmux`）用 `--session-id <令牌>` 启动。Claude Code 会沿用这个 ID【实测，第 9 节第 1 条】，所以令牌就是会话 ID，这条登记从一开始就是会话自己的。
2. **后台会话**没法指定 ID：`claude --bg` 忽略 `--session-id`，自己分配【实测，第 1 条】。所以不传 `--session-id`。会话先登记在令牌名下，一旦知道真实 ID 就改记到真实 ID 名下，下面三条谁先到算谁的：
   - 拉起之后，启动器从 `backgrounded · <短 ID> · <名字>` 这一行读出短 ID，再到 `claude agents --json` 里找 `id` 是它的那一行，那一行里有真实的 `sessionId`【实测】；
   - 会话自己的 `SessionStart` hook：输入里有真实 ID，环境里有令牌（见下）；
   - `asterism hr sync`：按短 ID 或名字再找一次那一行。
3. 用 `--settings <文件>` 的 `env` 块传 `ASTERISM_ROOT`、`ASTERISM_POSITION` 和 `ASTERISM_SPAWN`（令牌）。它能到达 hook 和 Bash 工具【实测，第 2 条】。`claude --bg` 只保证带上 `PATH` 和云厂商相关变量【文档】，随手 export 的环境变量不一定能进后台会话，而 `--settings` 的 `env` 块有文档保证。
4. 会话名 `<岗位>-<令牌前 8 位>`，给人看；没有打印短 ID 时，也靠它在 `claude agents --json` 里找到那一行。

**settings 文件里能写什么。** Claude Code 把这个文件的路径记在后台会话保存的选项里，每次恢复都再用它（见 3.3），所以里面关于身份的内容必须在会话的整个生命期里都成立。项目根、岗位和拉起令牌都成立。会话 ID 不成立：后台会话的 ID 是 Claude Code 给的，`/clear` 又会换掉它。所以文件里写的是令牌，由登记册把令牌对应到现在运行它的会话（`spawns`）。0.3.0 版在这里写的是预选 ID，变量叫 `ASTERISM_SESSION`。这个文件是 `.asterism/run/settings-<令牌>.json`，每次启动和恢复都重写一遍：身份不变，内容取项目当时的 `.asterism/claude-settings.json`，再加上第 6 节为无人看管的会话补的内容；恢复的后台会话会不会重新读它【未核实】。`--settings` 能否写多次文档没说【未核实】，所以两者合并成一份文件。

**信跟着 ID 走。** `registry.adopt` 改记登记的同时，在同一把锁里把这个岗位所有由旧 ID 领取或指派给旧 ID 的信一起挪过去。投递员通过 `registry.claim_mail` 领取，它拿的是同一把锁，替当前有效的那个 ID 领取。不管投递员和 hook 谁先到，信最后都记在真实会话名下，中间没有任何一刻会丢。真实 ID 还不知道的时候，信记在令牌名下，会话自己的命令也找得到：`asterism whoami` 和 `asterism mail` 查不到会话 ID 时退回到令牌。

**短 ID 不是会话 ID 的一部分。** `claude stop` 要的是短 ID。它是 `claude agents --json` 那一行的 `id`，也是 `CLAUDE_JOB_DIR` 的最后一段；在开发机上，9 个运行中的后台会话里有 4 个的短 ID 不是 `sessionId` 的开头【实测，只读，第 19 条】。登记册把它存成句柄，从不推算。

**带着一个已在使用的令牌、却换了 ID 来的会话**，只要原先占着这个位置的会话没有作为另一个进程在运行，就接替这个位置：`/clear` 之后的会话（同一个进程），或者恢复时 Claude Code 仍然另起的副本。原先的登记记为退役并指向接替者，信跟着挪过去。原先的会话还作为另一个进程活着时，新来的只是继承了环境，比如在会话的 Bash 工具里运行的 `claude -p`；不动它，也不给它岗位。

**始终没有变成会话的拉起。** 过了 120 秒既没有 `SessionStart`，`claude agents --json` 里也没有它的那一行，`asterism hr sync` 就关掉启动器打开的东西，把信放回队列，删掉登记和它的 settings 文件，并记一次启动失败（见 3.7）。

### 4.3 状态目录靠绝对路径找

`claude --bg` 拉起的会话在动文件前会自己进入 `.claude/worktrees/` 下的独立 git worktree【文档】，当前目录会变。所以状态目录不靠当前目录去找，而是用环境变量 `ASTERISM_ROOT` 指向项目根；没有这个变量时才从当前目录往上找 `POSITIONS.md`。进了 worktree 之后 `ASTERISM_ROOT` 仍然指向主项目【实测，第 9 节第 7 条】。

### 4.4 谁是 assistant

由脚本拉起的会话带着岗位标记（见 4.2）。没有岗位标记、又在放了岗位表的项目里加载了本插件的会话，就是 `assistant`。同一项目里用户开了多个会话时，它们都是 `assistant` 岗位的会话，回信各回各的。项目里没有岗位表时，所有 hook 什么都不做。

用户自己打开的会话登记的启动器是 `current`。脚本从不关闭它。带着岗位标记的后台会话从不这样登记，即使登记册不认识它的令牌（它的登记因为“始终没启动”被删掉了，或者登记册被重置过）：它是 `claude-bg` 会话，句柄取 `CLAUDE_JOB_DIR` 里的短 ID，所以脚本关得掉它。0.3.0 版里，每个真实的后台会话最后都成了 `current`，还带着别人终端的句柄（D2）。

**作为后台会话的 assistant。** 它登记的启动器是 `claude-bg`，句柄是 `claude attach` 和 `claude stop` 要的短 ID。有三条路会走到这里：

- `asterism assistant start` 拉起的，和别的后台会话一样有拉起令牌（见 4.2）。
- 它从另一个会话手里接管了岗位，同样有拉起令牌（见 5.4、5.5）。
- 它是用户在终端里打开过的 `assistant`，现在在同一个 ID 下作为后台会话再次出现：进程结束之后被接着跑起来的（见 5.5）。

用户敲了 `/bg` 之后，Claude Code 接着干的那个会话是新 ID，没有令牌【实测，第 23 条】。这个后台任务的 `state.json` 如果写明了它来自哪个会话（`movedFromSessionId`），它就接过那个会话的位置和信。后台任务目录下的文件不是稳定接口【文档：agent-view】，所以这条记录只当线索用，别的都不依赖它。既没有拉起令牌、也没有这条记录的后台会话，是用户自己派发的：它保持 `current`，脚本从不停掉它，它也不移交岗位。

**用户打开的会话所在的 Orca 终端。** 会话环境里有 `ORCA_TERMINAL_HANDLE`，什么也证明不了。从 Orca 终端里启动的每个进程都会继承它，tmux 的服务进程也一样；Claude Code 的后台守护进程还会把某个无关终端的标记传给每一个后台会话（第 18 条）。只有在会话的 `SessionStart` 时，并且下面几点全部成立，才给它记下句柄（`orca_handle`），判断在 `core.own_orca_terminal` 里：

- 这个会话不是后台会话；
- 它的 `claude` 进程有控制终端，并且从它往上、一直到这个终端启动的那个 shell，每个进程都在同一个终端上，都带着同一个句柄；
- 启动这个 shell 的进程读得到，而且它不带这个句柄。Orca 的终端宿主进程只给它启动的 shell 设这个变量，自己没有；tmux 窗格里的 shell 则是由一个继承了这个变量的 tmux 服务进程启动的【实测，第 29 条】。

每次 `SessionStart`（`/clear` 之后、在另一个终端里恢复之后）都重新取一次句柄；一旦看到会话成了后台会话就丢掉；往它那里发任何东西之前再查一遍（`launchers.terminal_is_own`）：登记的进程还活着，是 `claude`，还在同一个终端上，仍然带着这个句柄，而且不是后台会话；`orca terminal show` 把这个终端列为已连接，里面有一个 Claude 智能体。Orca 不报告终端里是哪个会话、哪个进程，所以进程这部分是在本机查的。哪一项不成立，句柄就丢掉，会话的信等它下一次收到提示。

### 4.5 hook 命令用 exec 形式

`hooks/hooks.json` 里的 8 条命令都写成 exec 形式：`"command"` 只放可执行文件 `${CLAUDE_PLUGIN_ROOT}/bin/asterism`，参数放在 `"args"` 里。

- exec 形式下 Claude Code 直接拉起可执行文件，不经过 shell；`${CLAUDE_PLUGIN_ROOT}` 作为普通字符串代入 `command` 和每个 `args` 元素，每个元素就是一个参数，插件装在带空格的路径下也不会被拆开。文档建议凡是引用路径占位符的 hook 优先用 exec 形式；shell 形式要给每处占位符加双引号【文档：hooks 的 Exec form and shell form】。
- Claude Code 2.1.352 支持这种写法：它的 `claude plugin validate` 给出的修法里就有 exec 形式，二进制里 hook 配置的字段说明含有 `args`（“Argument list for exec form”），改完后校验器不再对这些 hook 报警告【实测，针对当时的 7 条；第 8 条 `PermissionRequest` 是后来按同样的形式加的】。
- exec 形式没有 shell 兜底，`bin/asterism` 必须有可执行位（Git 里记录的是 100755）。
- 测试里按 exec 形式的语义（不经 shell、逐个参数传入）从一个带空格的插件路径运行了全部 8 条 hook【实测】。真实会话里由 Claude Code 调用这些 hook 的表现【未核实】。

## 5. assistant：没有人需要敲 `/bg` 和 `/clear`

需求要求：用户打开的会话要检查自己是不是后台会话，要有可复用的脚本把它转成后台会话，到上下文上限时由新会话接管。到 0.5.0 版为止，这些靠用户敲 `/bg` 和 `/clear`。2026-12-30 用户补充：工作流不能再要求使用者做这类操作。本节说明怎样只用有文档的命令和 hook 做到这一点；真实会话里看到的结果见 9.3。

### 5.1 检查是不是后台会话

两个依据：后台会话的环境里有 `CLAUDE_JOB_DIR`【文档】，交互会话里没有【实测】；`claude agents --json` 每条有 `kind: interactive|background` 和 `sessionId`【文档 + 实测】。`asterism assistant status` 两个都看，还会给出当前担任 `assistant` 岗位的那个后台会话。`SessionStart`（包括 `/clear` 之后）注入的岗位说明会告诉会话它是哪一种。

`CLAUDE_JOB_DIR` 是 `~/.claude/jobs/<短 ID>`【实测】。它的最后一段就是 `claude attach`、`logs`、`stop` 要的短 ID，也是这个会话在 `claude agents --json` 里那一行的 `id`。

### 5.2 用户不再需要敲什么

| 0.5.0 及以前要敲的 | 现在怎么做 |
| --- | --- |
| `/bg`，把 `assistant` 转成后台会话 | `asterism assistant start` 让它一开始就是后台会话（见 5.3）。用普通 `claude` 打开的 `assistant` 自己运行 `asterism assistant background` 就能转过去；它的终端在还有事没办完时被关掉，它自己接着在后台运行（见 5.5） |
| 每次变动之后再敲一遍 `claude attach <短 ID>` | `asterism assistant start` 一直守在终端里，自己重新接入（见 5.3） |
| 到上下文上限时敲 `/clear` | 后台的 `assistant` 把岗位移交给一个上下文全新的会话（见 5.4）。在终端里的 `assistant` 由 Claude Code 压缩，hook 把上下文补回来（见 5.5） |
| 随便敲点什么，好让它读到在等的信 | 等信进程能活一天；没有等信进程的后台 `assistant` 被停掉再带着信恢复；在自己的 Orca 终端里的 `assistant` 通过 Orca 唤醒（见 3.3） |

留给用户的事，以及为什么留着：

- **打开 `assistant`**：`asterism assistant start`，或者 `claude`。想和哪个会话说话，总得有人去打开它。
- **信任提示，每个工作区一次。** 这是 Claude Code 在问用户，脚本不能替用户回答（见 12.7）。`asterism assistant start` 让 Claude Code 在这个终端里显示它自己的提示，用户接受之后接着往下走。
- **`assistant` 自己的权限提示。** 它是用户对话的会话，照常弹提示（见 6.2）。没人接入的后台 `assistant` 会停在提示上等，和任何 Claude Code 会话一样。
- **在普通终端里运行 `asterism assistant background` 之后**，自己运行一次 `asterism assistant start`。在 Orca 或 tmux 里会替它开出标签页或窗口；普通的终端模拟器里，脚本没法开窗口。
- **在普通终端里、等信进程又不在了的 `assistant`**，它的信等用户下一次说话（见 3.3）。

### 5.3 `asterism assistant start`：一开始就是后台会话，终端跟着它走

`asterism assistant start` 先找担任 `assistant` 岗位的后台会话（`assistant.holder`），找不到就像拉起别的后台会话一样用 `claude --bg` 启动一个（见 4.2：有拉起令牌，启动器是 `claude-bg`，登记在 Claude Code 分配的 ID 名下），然后把 `claude attach <短 ID>` 作为子进程运行。找到的会话进程已经不在了也照样接入：`claude attach` 会在原 ID 下把停掉的会话重新启动【实测，第 22 条】。

**这个包装进程不退出。** `claude attach` 不管怎么结束，返回的都是 0【实测，第 21 条】：用户用 `Ctrl+Z` 离开；或者用 `←`、`/exit`、连按两次 `Ctrl+C` 离开，这三种先进到 agent view，再从那里回到 shell；或者会话被外面停掉，这时它在一秒内打印 `Session <id> has exited`，同样返回 0。退出码什么也说明不了，所以包装进程去读登记册和 `claude agents --json`（`assistant.after_attach`）：

| `claude attach` 返回时看到的情况 | 它怎么做 |
| --- | --- |
| 正在移交，或者会话标着 `waking`，或者状态是 `starting` | 等这件事结束。标记是在停掉任何东西之前写下的，所以它不会把一次重启当成用户离开。等待有上限 |
| 岗位现在由另一个会话担任 | 接入那个会话 |
| 会话为了送信被重启过（它的 `wakes` 计数变了） | 重新接入它 |
| 会话在运行，什么都没变 | 用户自己离开了：结束，并说明怎么回来 |
| 会话没在运行，也没有什么事在进行 | 有人把它停了：结束，并照实说明。给它的信会把它恢复（见 3.3），下一次 `asterism assistant start` 会重新打开它 |

包装进程从不在已有的会话旁边另起一个，也从不停掉会话。

**信任提示。** 输入输出是管道时，`claude --bg` 拒绝没被信任过的工作区（`Workspace not trusted`，见 12.7）。遇到这种情况而用户又在终端前，包装进程把同一条命令再运行一次，这次把终端直接交给它。于是 Claude Code 显示它的提示（“Accessing workspace: ... Yes, I trust this folder / No, exit”）【实测，第 32 条】。用户拒绝时 `claude --bg` 以 1 退出；包装进程说明没有启动会话，不留下任何东西，也不记录问题，因为这是用户的选择。接受的情况没有试过【文档：用户接受之后会话启动】；那时命令的输出读不到，所以按启动时起的名字找会话，或者等它自己的 `SessionStart`。

### 5.4 后台的 assistant 到上下文上限：新会话接管

这就是需求里说的“准备 `/clear` 并由新会话继续接管”，只是不用 `/clear`。实现是 `lib/asterism/assistant.py` 里的 `handover_run`（类型 `limit`）和 `hooks.py` 里的 `_assistant_turn_end`。

| 环节 | 机制 |
| --- | --- |
| 交接内容 | `Stop` hook 发现占用到了 `retire_pct`，返回 `decision: "block"`：用 `asterism assistant handoff write` 写交接内容，告诉用户接下来由新会话接管，然后结束这一轮。交接内容走命令行，是因为后台会话不能用文件工具往共享的检出目录里写，它自己的工作树里又是另一个 `.asterism/`；命令行通过 `ASTERISM_ROOT` 找到项目（见 4.3） |
| 计划 | 下一轮结束时，`Stop` hook 记下这次移交就返回。一个脱离出去的进程在 `close_delay_seconds` 之后执行它，和关闭会话的做法一样（见 3.5） |
| 开始 | 在投递员的锁里，并且期间没有提示到达过这个会话：接任者登记在一个拉起令牌名下，前任指向它，前任的信和未结任务移到它名下 |
| 启动 | `claude --bg` 启动一个上下文全新的会话。它的 `SessionStart` 注入岗位说明、交接内容和未结任务（这些任务此时已经在它名下）；它的第一条提示说明它接管了岗位，并让它告诉用户 |
| 移交 | 等接任者的 `SessionStart` 到了之后：前任记为退役，带着指向接任者的指针，再用 `claude stop` 停掉。它的对话还在 |
| 跟过去 | 用户终端里的 `claude attach` 返回，`asterism assistant start` 接入接任者（见 5.3） |

真实运行里，接任者在启动后 0.3 到 0.4 秒就绪，前任在移交开始后大约半秒被停掉【实测，第 33 条】。

**岗位每一刻都有会话担任，信也不会丢。** 接任者在启动之前就登记好了，所以给 `assistant` 的信每一刻都找得到会话：移交开始之前是前任，之后是接任者。接任者启动不了，或者它的 `SessionStart` 在 `handover_wait_seconds` 之内没有到，整件事原样撤回：启动了的东西停掉，登记和它的 settings 文件删掉，信移回去，前任继续担任岗位；这期间被它拒绝的提示作为一封信回到它那里，由它给用户看。`assistant` 会收到一封通知，只发一次；下一次尝试像启动失败那样隔一段时间再做（见 3.7），这期间 Claude Code 自己会压缩。执行移交的进程中途没了的，由 `asterism hr sync` 收尾：还没开始的现在执行，接任者已经启动的做完，否则撤回。

**时间窗里的提示不会丢**（`hooks.py` 里的 `_assistant_prompt`）：

- *已计划，还没开始。* 这时有提示到达会话，移交就取消（`UserPromptSubmit`），会话照常处理这条提示。它接下来做的事不在交接内容里，所以这一轮结束时会再要一次交接内容，之后重新计划移交。原来要执行第一次计划的进程发现计划没了，什么也不做。等信进程唤起的一轮也这样算。
- *已经开始。* 这个会话不能再接提示，否则两个会话就各走各的了。hook 拒绝它（`decision: "block"`），用户会看到原因和自己敲的内容，文字留在 `.asterism/run/` 里。随后 `asterism assistant start` 打开接任者时用的不是 `claude attach`，而是 `claude --resume <会话ID> "<提示>"`：在终端里，这条命令把提示发给正在运行的后台会话并接入，提示是作为用户自己的提示到达的，会话正忙时它排队等这一轮结束【实测，第 30 条】。十秒之内没有包装进程来取这段文字时，接任者会收到一封信，信里请它把这段文字原样给用户看。只靠信不行：通过 hook 到达的文字，会话不会当成用户的提示去执行【实测，第 31 条】。
- *已经移交。* 前任不再担任岗位。往它那里敲的提示被拒绝，原因里写明 `assistant` 现在在哪里。

有一个时间窗从外面关不上，和任何一次停止一样（见 3.5）：在最后一次检查和 `claude stop` 之间的那一瞬间提交、Claude Code 还没来得及运行 hook 的提示。画面切换时已经敲出来但还没提交的文字也会丢。

**达不到的阈值。** 会话的上下文比它第一轮结束时增长了四分之一以上，才会移交（`assistant.due`）。阈值如果比光是岗位说明占的还低，每个接任者从第一轮起就超过它；这时会话留着不动，由压缩处理。

### 5.5 用普通 `claude` 打开的 assistant

它就在原地工作，同样不用敲任何东西。

**到上下文上限时**，Claude Code 压缩它，hook 把上下文补回来：

| 环节 | 机制 |
| --- | --- |
| 自动准备 | `Stop` hook 发现占用超过阈值时，让它把交接内容写进 `.asterism/handoff/assistant.md`（每个会话只提示一次） |
| 压缩前 | `PreCompact` hook 的 stdout 告诉摘要要保留岗位身份、未结任务的信件编号和交接内容 |
| 压缩后 | `SessionStart`（`compact` 来源）重新注入岗位说明、名下未结任务的清单和交接内容【实测，第 8 条】 |
| 用户还是敲了 `/clear` | `SessionStart`（`clear` 来源）在同一进程里触发，注入交接内容；新会话接过旧会话的岗位和名下的任务 |

压缩后补回的内容对防止偏移的实际效果【未核实】。

**按要求转到后台：`asterism assistant background`。** 用户想让 `assistant` 到后台去时，由 `assistant` 自己运行这条命令。这一轮结束之前什么都不发生；结束之后 `handover_run`（类型 `convert`）做的事和 5.4 一样，只有两点不同。接任者是对话的一个副本：`claude --bg --resume <会话ID> --fork-session`，加上 `--name`、`--plugin-dir`、`--settings` 和模型。还在运行的会话不能搬走，只能复制【文档】；用户打开的会话没有保存下来的选项，所以要把参数给上。副本带着完整的对话，插件也加载了【实测，第 25 条】。另一点是，原来的会话在用户的终端里：不停掉它，也不往里敲任何东西。它记为退役，谁往里敲字，就告诉谁 `assistant` 现在在哪里。新的界面，也就是 `asterism assistant start`，在会话位于 tmux 里时开在一个新的 tmux 窗口里，位于 Orca 里时开在一个新的 Orca 标签页里，开在用户自己的窗口旁边，不抢焦点（`assistant_view: none` 可以关掉）。在普通终端里什么也开不了，会话会说明用哪条命令打开 `assistant`。

**进程结束时还有事没办完，就转到后台。** 用户只需要关掉终端。这时 Claude Code 会运行 `SessionEnd`，原因是 `other`【实测，第 24 条】。hook（`session_end`）看这个会话是不是还有要盯到底的事（`assistant.pending_work`：领了还没回复的任务，在等它的或者它还没确认的信，它发出去还没得到回复的任务）。有的话，一个脱离出去的进程等它的进程没了之后把会话接着跑起来：`claude --bg --resume <会话ID>`，带同样那些参数（类型 `continue`）。Claude Code 会在原地继续这样的会话，ID 不变，只是成了后台会话【实测，第 26 条】；万一它另起了副本，副本接替位置。hook 必须马上返回，因为所有 `SessionEnd` hook 一共只有 1.5 秒【文档】。进程在 hook 运行之前就被杀掉的，由 `asterism hr sync` 发现。`/clear`、用 `/resume` 切换、登出之后不继续；没有事在等的会话不继续；`assistant_continue: never` 时不继续。`asterism assistant resume-bg <会话ID>` 可以手工做这件事。

**用户还是敲了 `/bg`。** Claude Code 结束这个会话（`SessionEnd`，原因 `prompt_input_exit`），在一个新 ID 的后台会话里接着干（`SessionStart`，来源 `fork`）【实测，第 23 条】。那个会话接过原会话的位置和信（见 4.4）。

### 5.6 为什么仍然不往终端里敲键

会话没有自己执行斜杠命令的接口，别的会话发来的 `/compact` 之类也只当普通文本【文档】。脚本要执行 `/bg` 或 `/clear`，只能往终端里敲键（`orca terminal send`、`tmux send-keys`）。Asterism 仍然不这样做：

- **已经没有什么事需要它了。** 上面的一切用的都是有文档的命令和 hook 决定：`claude --bg`、`claude attach`、`claude stop`、带或不带 `--fork-session` 的 `claude --bg --resume`、`claude --resume <ID> "<提示>"`、`Stop` 和 `UserPromptSubmit` 里的 `decision: "block"`、`orca terminal create`、`tmux new-window`、`orca orchestration send`。
- **敲进去的键落在终端当时所在的地方。** 用户可能正在打字，可能开着一个对话框，终端可能正被别的程序占着。脚本看不出是哪一种，敲下去的键也收不回来。
- **`/bg` 根本保不住这个会话。** 它结束这个会话，另起一个新 ID 的会话，终端则回到 shell（第 23 条）。
- **Orca 要求智能体不要往别的智能体的输入框里敲字。** `orca orchestration send` 是它规定的联系智能体的方式；随后出现在终端里的那条检查命令是 Orca 敲的，不是 Asterism 敲的。

代价就是 5.2 的最后一条：在普通终端里、等信进程又不在了的 `assistant`，要等用户下一次说话。

## 6. 权限配置

无人值守的会话遇到权限确认会停下来等人，整条链就停了：没有人接入的后台会话会一直停在提示上，`claude agents --json` 把它列为 `blocked`、`waiting`，`waitingFor` 是 `"permission prompt"`【文档：agent-view】。岗位会话没有人看着，所以岗位会话从不停在提示上：本该弹提示的调用被拒绝，并告诉会话接下来怎么办。本节的【文档】指 2026-12-30 查阅的文档。

### 6.1 岗位会话的 settings 文件

- 项目级专用配置 `.asterism/claude-settings.json`，所有由 Asterism 拉起的岗位会话用 `--settings` 带上。它可以提交进仓库。
- 默认内容不改变权限模式，只放行工作流自己的命令（`Bash(asterism *)`），效果就是保留默认的会话权限。当前版本在终端里的内置默认模式是 `auto`，`auto` 不可用时会话以手动模式启动【文档：permission-modes，v2.1.283 起】。
- 用户想统一调整时只改这一个文件，比如加放行规则或 `permissions.defaultMode`。
- 岗位表的 Permission mode 列可以按岗位覆盖，转成 `--permission-mode`，优先级最高。
- 不改项目的 `.claude/settings.json`。

选专用文件而不是 `.claude/settings.json` 的理由【文档：settings、permissions】：

- `.claude/settings.json` 对在这个项目里开的所有会话生效，包括用户自己平时开的，提交之后还包括协作者；专用文件只影响 Asterism 拉起的岗位会话。
- `auto`、`bypassPermissions` 写在项目的 `.claude/settings.json` 里不生效，`denyInsteadOfPrompting` 也不能由仓库设置；这些都可以通过 `--settings` 设置。
- 项目已有 `.claude/settings.json` 时要合并，有改坏用户配置的风险。

优先级从高到低：组织托管配置，`--settings`，`.claude/settings.local.json`，`.claude/settings.json`，`~/.claude/settings.json`。`--permission-mode` 参数高于所有 settings。

### 6.2 不留没人能回答的提示

文档提供的手段，以及各自的取舍：

| 手段 | 文档页 | 作用 | 结论 |
| --- | --- | --- | --- |
| `permissions.denyInsteadOfPrompting: true` | settings-reference 的 “permissions.denyInsteadOfPrompting”；settings 的 “Settings precedence” | Claude Code 拒绝本来要停在提示上的调用，回合继续。它和会话所处的权限模式一起起作用：放行规则、权限模式或 auto 模式的分类器批准的调用照常执行。从用户 settings 和 `--settings` 设置有效，仓库不能设（v2.1.319 起）。它还会去掉 `AskUserQuestion`、`EnterPlanMode`、`ExitPlanMode`，并取消 MCP server 的输入请求，这些等待是 hook 管不到的。Claude 读到的拒绝文字是固定的 | **采用**，作为兜底：写在为岗位会话生成的 settings 文件里 |
| 以 `deny` 加 `message` 回答的 `PermissionRequest` hook | hooks 的 “PermissionRequest” | 在 Claude Code 准备请求权限时运行，或者在因为没人可问而要拒绝调用时运行。`hookSpecificOutput.decision.behavior: "deny"` 拒绝调用，`message` 告诉 Claude 原因；不带 `interrupt` 时会话继续。什么都不输出的 hook 不做决定 | **采用**，作为说明：它能说清接下来该怎么办，那个设置做不到 |
| `dontAsk` 权限模式（`permissions.defaultMode`、`--permission-mode`） | permissions 的 “Permission modes”；permission-modes | 拒绝一切本来要弹提示的调用 | 不作为默认。它本身是一种模式，会替换会话原本的模式：在这里默认的 `auto` 模式下，分类器的批准就没有了，被拒绝的会比现在多得多。它还会覆盖 Permission mode 列。用户仍然可以在那一列里选它 |
| `bypassPermissions`，或者回答 `allow` 的 `PermissionRequest` hook | permission-modes；hooks | 一切都放行，所以不弹提示 | 不采用：这是在授权。岗位会话能做什么由用户决定 |
| `--permission-prompts none` | headless | 对单次非交互的 `-p` 运行做同样的拒绝 | 不适用：岗位会话不是 `-p` 运行 |
| `Notification` hook（`permission_prompt`、`agent_needs_input`） | hooks 的 “Notification” | 提示等了大约六秒后发出通知；`agent_needs_input` 只在终端里开着 agent view 时触发 | 不采用：它报告等待，但不结束等待 |
| 保留提示并通知上级（`asterism hr sync`） | agent-view 的 “Read session state from a script” | 会话一直等到有人接入并回答 | 只在用户把提示改回来时作为后备保留（见 6.3） |

选了两层，因为各自覆盖对方覆盖不到的地方，而且两层都只拒绝：

1. **设置。** `lib/asterism/launchers.py` 的 `build_settings` 在为会话生成的 settings 文件里加上 `permissions.denyInsteadOfPrompting: true`。有了它就没有东西会等，包括提问工具和 MCP 的输入请求，也包括 hook 失败或超时的时候。
2. **hook。** `hooks/hooks.json` 里有一个 `PermissionRequest` hook（`asterism hook permission-request`）。对脚本拉起的岗位会话，它回答 `deny` 并带一段说明：这次调用是被拒绝而不是在询问，不要等待也不要重复同一个调用，任务能用别的办法完成就继续做，否则用信把确切需要的东西告诉上级，包括工具、确切的命令或路径，以及原因。`SessionStart` 时注入的岗位简报会提前说明同样的内容。每次拒绝在日志里记一行 `permission-refused`。

它做什么、不做什么：

- **不授予任何东西。** 两层都不放行任何调用。会话的权限模式、放行规则或 auto 模式的分类器批准的调用照旧执行；被拒绝的只是本来要弹提示的那些。
- **不动用户自己的会话。** 那个设置只在为拉起的会话生成的文件里。hook 在插件里，所以会在每个加载了插件的会话里运行，但它只为脚本拉起的、岗位不是 `assistant` 的会话作答：依据是登记册里的登记，或者只有拉起时的 settings 文件才会设置的拉起令牌。对其他任何会话它什么都不输出，也就是不做决定，Claude Code 照常弹提示。`asterism assistant start` 把 `assistant` 启动成后台会话时，它也仍然保留自己的提示。
- **可以改回弹提示。** `.asterism/config.json` 里的 `unattended_prompts` 默认是 `deny`；设成 `ask` 时两层都不加。那时 `asterism doctor` 会警告岗位会话会停在提示上。
- **尊重显式的选择。** `.asterism/claude-settings.json` 里自己写了 `permissions.denyInsteadOfPrompting`（`true` 或 `false`）时，这个值原样传下去，hook 也按它来，不管 config 怎么写。那个文件里的其他内容都原样传下去，包括 `permissions.defaultMode`。Permission mode 列照旧转成 `--permission-mode`：模式决定什么不用问就能执行，拒绝只针对这个模式下仍然要问的那些。
- **出路是发信。** 被拒绝的会话写信给上级，一路传到面对用户的 `assistant`。之后由用户决定是否在 `.asterism/claude-settings.json` 里放行那条命令。这个决定是用户的，不自动化。

文档列出 `denyInsteadOfPrompting` 生效的场合是 `-p` 运行、交互式终端会话、VS Code 扩展、桌面应用、子智能体和 agent teams。后台会话不在这个列表里，它在后台会话里是否生效【未核实】；hook 不依赖它。`PermissionRequest` hook 的 `deny` 在后台会话里是否如文档所说地生效，同样【未核实】。到目前为止的真实会话运行里没有出现过权限提示，因为所有测试会话都处于 `auto` 模式。

### 6.3 Orca 的检查命令需要什么，`hr sync` 怎么说

Orca 标签页里没有等信进程的会话，用 `orca orchestration send` 唤醒（见 3.3）。之后 Orca 会让会话运行 `orca-ide orchestration check`，而 `Bash(asterism *)` 不放行这条命令【实测，第 9 节第 6 条】；在提示会被拒绝的情况下，被唤醒的会话就完全读不到它的消息了。所以为 `orca-tab` 启动器启动的会话生成的 settings 文件多一条放行规则：`Bash(orca-ide orchestration check *)`。它只放行这一个子命令，不放行 Orca CLI 的其他任何东西，也绝不放行裸命令名 `orca`（见 12.4）。这条规则是否匹配真实会话里 Orca 键入的命令【未核实】。

`claude agents --json` 把某个会话列为在等待时，`asterism hr sync` 给它的上级岗位发一封通知，用的是列表自己的说法。列表里有 `state`、`status`，`status` 是 `waiting` 时还有 `waitingFor`。文档记载的取值是 `permission prompt`、`input needed`、`sandbox request`、`worker request` 和 `dialog open`【文档：agent-view 的 “List sessions as JSON”】；通知照引这个值并用一句话说明它的意思，其他文字则原样引用。只有 `blocked` 状态而没有 `waitingFor` 时，就照这个样子报告：实测中回合结束时说“做不下去”的会话也是 `blocked`，哪里都没有权限提示【实测】，所以单凭 `blocked` 从不说成是权限提示（D10）。提示会被拒绝时，岗位会话本来就不该被列为停在权限提示上；保留这封通知，是为了把提示改回来的项目，为了沙箱请求（`PermissionRequest` hook 不为它运行【文档：hooks】），以及为了说自己做不下去的会话。`waitingFor` 的这些取值没有一个在真实会话里见到过【未核实】。

## 7. MCP server

`asterism mcp` 是可选件，默认不启用。

- 值得提供：受限模式的会话没有 Bash 工具，只能靠 MCP 用邮箱；工具带参数结构，比拼命令行不容易出错；其他支持 MCP 的智能体可以复用同一套工具。
- 不默认启用：每个会话要多一个常驻子进程；MCP 子进程拿到的 `CLAUDE_CODE_SESSION_ID` 是启动时的值，`/clear` 之后不更新【文档】，而 Bash 里每次调用拿到的都是最新值。所以命令行是主接口，MCP 是它的薄包装。服务器会向登记册查询：它的拉起令牌（或者那个旧 ID）的位置现在由哪个会话占着。
- 实现：标准库手写的 JSON-RPC over stdio，只实现 `initialize`、`tools/list`、`tools/call`、`ping`。
- 其中两个工具属于快速 Issue：`issue_list` 和 `issue_draft`。没有任何工具会发送报告（见 11.2）。
- 拉起岗位会话时，脚本现生成一份用绝对路径的 `.asterism/run/mcp-config.json` 再用 `--mcp-config` 传入。`${CLAUDE_PLUGIN_ROOT}` 在独立的 `--mcp-config` 文件里是否展开【未核实】，所以不依赖它；`mcp/asterism.mcp.json` 只是带占位路径的示例。

## 8. 技术选型

| 项 | 选择 | 理由 |
| --- | --- | --- |
| 语言 | Python 3.9 或更高，只用标准库 | Fedora 和 RHEL 系默认都有 `python3`；JSON、文件锁、子进程、单元测试都在标准库里。bash 写带状态的逻辑容易出错，Go 和 Rust 要编译 |
| 岗位表格式 | Markdown 表格 | 既是给人和智能体读的文档，又能按行解析。YAML 在标准库里没有解析器，`tomllib` 要 Python 3.11 以上 |
| 入口 | `bin/asterism`（bash 包装） | 插件的 `bin/` 目录在插件启用时进入 Bash 工具的 `PATH`【文档】，会话里可以直接敲 `asterism`。claude.ai 不接受带 `bin/` 的插件，目前不打算发布到那里 |
| 状态存放 | 目标项目根目录下的 `.asterism/` | 岗位表是项目级的，状态跟着项目走。目录里自带 `.gitignore`，忽略运行时状态，两个配置文件可以提交 |
| 并发控制 | 邮箱靠原子改名；登记册靠 `fcntl.flock` 加原子替换 | JSON 文件能让人和智能体直接打开看，更符合登记册的用途 |
| 监视器 | 独立进程里的轮询循环，有靠时间推进的事时自动启动，没事了就退出（见 3.8）；长期托管只给 systemd 用户单元模板，不自动安装 | 发信时会就地路由一次，各会话的 hook 也会顺手扫一遍，但等待之后的重试、会话崩溃后的重投，在所有会话都空闲时需要有一个进程来做。每个项目一个分离进程，用文件锁保证只有一个 |
| 安装方式 | `claude --plugin-dir <路径>` 按会话加载 | 不需要安装任何东西。`--plugin-dir` 在 `/bg` 时会带过去【文档；实测，第 23 条】，脚本拉起岗位会话时也传这个参数，把用户打开的会话转成后台会话时同样会传（见 5.5） |
| 测试 | 标准库 `unittest`，`claude`、`orca`、`tmux`、`gh` 用假的可执行文件代替 | 不拉起任何真实会话，也不提交任何 Issue |

## 9. 真实会话验证结果

2026-12-30 之前只用过替身：测试说明的是脚本发出了正确的命令、状态流转正确，不是 Claude Code 和 Orca 拿到这些命令之后会怎么做。2026-12-31，在开发机上（Fedora 45、Claude Code 2.1.352、Orca 1.4.326、Asterism 0.3.0）用一次性测试项目和真实会话验证了下面这些条目，岗位会话用的是 `claude-haiku-5-5`。开始前先用 `asterism doctor`（第 12 节）检查了前提条件；它本身不验证其中任何一项。【实测】指那次运行中观察到的结果。

| # | 问题 | 结果 |
| --- | --- | --- |
| 1 | `claude --bg --session-id <UUID>` 是否接受事先选定的会话 ID？ | **不接受**【实测】。Claude Code 打印 `warning: --bg manages the session id; ignoring --session-id`，自己分配 ID，`claude agents --json` 报告的是这个 ID。交互会话（`claude --session-id`，不带 `--bg`）会沿用选定的 ID。见 D1。 Asterism 0.4.0 不再依赖它：后台会话先以拉起令牌登记，再改记到真实 ID 名下，2026-12-31 的重新验证确认了这一点【实测】。 |
| 2 | `--settings` 里的 `env` 能否到达 hook 和 Bash 工具？ | 能【实测】：两处都有 `ASTERISM_ROOT`、`ASTERISM_POSITION`、`ASTERISM_SESSION`。后台会话里的 `ASTERISM_SESSION` 是第 1 条里被忽略的那个预选 ID。（这是 0.3.0 版的情况。现在文件里放的是 `ASTERISM_SPAWN`，见 4.2。） |
| 3 | 以退出码 2 结束的 `asyncRewake` hook 能否唤醒空闲会话，`timeout: 3600` 是否被接受？ | 对后台会话成立【实测】：信件到达约一秒后被唤醒；等待进程在空闲 645 秒后仍然存活。当时交互会话里没有试，也没有等满 `wait_max_seconds`。此后超时改成了一天，交互会话也被唤醒过（第 27 条）。 |
| 4 | `claude stop` 之后用 `claude --resume <ID> --bg "<提示>"` 是否沿用同一个 ID？ | **按 Asterism 传的参数不成立**【实测】。带着 `--plugin-dir` 和 `--settings` 时，Claude Code 会另起一个新 ID 的副本（`the flags you passed started a copy`）；不带参数时才沿用原会话和它保存的选项。见 D4。 Asterism 0.4.0 恢复后台会话时不带参数：重新验证中四次恢复（其中一次是停掉再恢复的唤醒）都沿用了原 ID，没有产生副本【实测】。 |
| 5 | `Stop` hook 里启动的分离进程能否活过会话本身并完成关闭？ | 能【实测】，Orca 标签页成立，登记正确的后台会话也成立。 在 0.4.0 上重新验证，不需要人工修正登记：四次关闭全部 `ok`【实测】。 |
| 6 | 用 `orca terminal create --command` 启动的会话，Orca 是否认作智能体，`orca orchestration send --to <句柄>` 能否唤醒它？ | 能【实测】：Orca 报告 `agentIdentity: claude`，会话执行了 Orca 键入的检查命令并确认了信件。前提是项目必须是 Orca 已知的工作区，否则会得到 `selector_not_found`（D7）。被唤醒的会话要运行 `orca-ide orchestration check`，而 `Bash(asterism *)` 不放行这条命令。（此后为 Orca 标签页里的会话生成的 settings 文件已经放行这一条命令，见 6.3。） |
| 7 | 后台会话进入自己的 worktree 之后，`ASTERISM_ROOT` 是否仍指向主项目？ | 是【实测】。会话的转录文件随之搬走，所以 `SessionStart` 时登记的转录路径会过期（用量是按 hook 输入里的路径算的，不受影响）。 |
| 8 | `SessionStart`（source 为 `compact`）能否重新注入岗位上下文？ | 机制成立【实测】：`/compact` 之后 `PreCompact` hook 运行了，完整的岗位说明作为附加上下文送达。防止任务跑偏的效果没有评估。 |
| 9 | exec 形式的 hook 在真实会话里表现如何？ | 符合预期【实测】：七条 hook 命令全部以 `claude` 为直接父进程运行，中间没有 shell。 |
| 10 | `/bg` 之后会话 ID 会不会变？ | **会**【实测，第 23 条】：`/bg` 结束这个会话，Claude Code 在一个新 ID 的后台会话里接着干。 |
| 11 | 在每个受支持的 Python 版本上都能运行吗？ | 能【实测，2026-12-31，GitHub Actions，ubuntu-24.04】：全部测试在 3.9、3.10、3.11、3.12、3.13、3.14、3.15 上通过，并且每个 pull request 都会在 CI 里跑一遍（`.github/workflows/tests.yml`）。测试用的是替身，所以这说明的是 Python 代码本身，不是真实会话。 |
| 12 | Orca worker 嵌套的上限 | 不再需要：Orca 1.4.326 自带的指南没有写上限，1.2 的论证也不再依赖它。 |
| 13 | 真实的 `gh issue create --repo ... --title ... --body-file -` 会怎样 | 没有运行：那会在公开仓库里真的提一个 Issue。 |
| 14 | GitHub 怎么显示 `.github/ISSUE_TEMPLATE/problem-report.yml` | 符合设计【实测，2026-12-30】：选择页列出 "Problem report"；表单显示提醒、必填的报告栏和确认框，以及可选的描述。 |
| 15 | `claude --version` 会不会发起网络请求？ | 不会【实测，2026-12-30】。把它放在单独的网络命名空间里运行，其中所有 IPv4、IPv6 地址都指向本机，并在 TCP 443、80、8080、53 和 UDP 53、443 上监听：它打印了版本号，运行期间和结束后十秒内都没有发起任何连接。同样的办法抓到了一条确实会联网的对照命令。 |
| 16 | 11.2 里的智能体标志是否出现在每一种会话里，进程名是否是 `claude`？ | 后台会话和 Orca 标签页里的交互会话都成立【实测】：Bash 工具和 hook 里都有 `CLAUDECODE`、`CLAUDE_CODE_ENTRYPOINT`、`CLAUDE_PID`、`CLAUDE_CODE_SESSION_ID`；`CLAUDE_JOB_DIR` 只在后台会话里有；`CLAUDE_PLUGIN_ROOT` 和 `CLAUDE_PROJECT_DIR` 只在 hook 里有；进程名是 `claude`。tmux 里的会话和其他版本没有试。 |
| 17 | 关于已记录问题的提示能否到达用户？ | 能【实测】。岗位说明里的那一行能到达模型；失败命令的标准错误能到达模型；失败 hook 的标准错误显示在用户界面上。 |
| 18 | `asterism doctor` 读到的东西在拉起的会话里是否成立？ | 部分不成立【实测】。后台会话的环境来自 Claude Code 的后台守护进程，而不是运行 `claude --bg` 的那个 shell。在开发机上，每个后台会话带的都是另一个无关 Orca 终端的 `ORCA_TERMINAL_HANDLE` 和 `ORCA_WORKTREE_ID`（D2、D5）。 |
| 19 | 后台会话的短 ID 是不是它会话 ID 的开头？ | 不一定【实测，只读，修复缺陷期间】。开发机上的 `claude agents --json` 里，9 个运行中的后台会话有 4 个的 `id` 不是 `sessionId` 的开头；加 `--all` 列出的 1283 个里有 4 个。每个 `id` 都有对应的目录 `~/.claude/jobs/<id>`，也就是 `CLAUDE_JOB_DIR` 指的那个。同一份列表里出现过的状态有 `working`、`done`、`stopped`、`failed`，状况有 `idle`、`busy`、`waiting`。某一刻有一行的状况是 `waiting`，有一行的 `waitingFor` 里有文字；是不是同一行、文字是什么，没有记下来。 |
| 20 | Claude Code 怎么记录一个工作区被信任过？ | 只靠读取得出，见 12.7。项目上面的某个目录被信任过，对 `claude --bg` 够不够【未核实】。 |

第 19、20 条不属于 2026-12-31 那次运行。它们来自同一台机器、同一版本上的只读命令（`claude agents --json`、读文件）；没有为它们启动任何会话。

所有测试会话都运行在 `auto` 权限模式下，这是这台机器的默认设置。整个过程没有出现过权限提示，所以分不清 `asterism` 命令是被 `Bash(asterism *)` 放行的还是被 auto 模式放行的，出现权限提示时的表现仍未核实。

### 9.1 发现的缺陷

下面这些是那次运行中发现的，十条都已在 0.4.0 版里修复。自动化测试用一个按实测行为编写的 `claude` 替身覆盖这些修复（带 `--bg` 时忽略 `--session-id`，打印 `backgrounded` 那一行，带参数恢复时另起副本，在 `claude agents --json` 里列出自己的会话，拒绝未信任的工作区）。2026-12-31 用真实会话重新验证了这些修复（两个会话共六次 `claude --bg` 启动，模型 `claude-haiku-5-5`）：D1、D2、D4、D5、D6、D7、D8 成立；D3 和 D9 部分成立（关闭、不留登记、不立刻重试都成立；关闭失败、用户打开的会话从不被唤醒、等待时间翻倍、`spawn_max_attempts` 次后停止都没有发生）；D10 没有测试，因为没有会话被列为 `blocked`。“位置”一栏写的是 0.3.0 版里的位置；最后一栏说明改了什么、在哪一节有说明。

| # | 缺陷 | 位置 | 修复（0.4.0） |
| --- | --- | --- | --- |
| D1 | 后台会话的预选 ID 被忽略（第 1 条）。它的登记和它认领的信件都停在一个不存在的 ID 上，真实会话没法确认，也没法答复任务。 | `launchers.py`（`--session-id`）；`courier.py`、`cli.py`、`assistant.py`（先登记再认领）；`mailbox.py` | 带 `--bg` 时不再传 `--session-id`。会话在拉起令牌名下拉起，再由 `claude agents --json`、它自己的 `SessionStart` hook 或 `hr sync` 改记到真实 ID 名下；它的信在同一把锁里跟着挪（见 4.2） |
| D2 | 真实的后台会话通过 `ASTERISM_POSITION` 把自己登记成用户打开的会话（`launcher: current`），并取了环境里的 `ORCA_TERMINAL_HANDLE`，而那个句柄属于另一个 Orca 终端。 | `hooks.py`（`session_start`） | 带着拉起令牌的会话接下为它登记的那个位置，启动器是 `claude-bg`。任何会话都不再从环境里读终端句柄（见 4.2、4.4） |
| D3 | 这样的会话永远不会被脚本关闭（`a session the user opened is not closed by scripts`）：进程还在跑，登记表却写着 `closed`。唤醒它时会把 `orca orchestration send` 发给那个别人的终端（读代码得出，没有触发）。 | `launchers.py`（`close`、`wake`） | 它登记为 `claude-bg` 并带着短 ID，用 `claude stop` 关闭。用户打开的会话从不被唤醒，只往 `orca terminal create` 返回的句柄发消息。没关成的会话不再被记成已关闭（见 3.3） |
| D4 | 恢复时又带上了 `--plugin-dir` 和 `--settings`，于是 Claude Code 另起一个新 ID 的副本（第 4 条）。`claude stop` 之后的唤醒和关闭之后的恢复都受影响。 | `launchers.py`（`claude_argv`） | 后台会话用 `claude --bg --resume <ID> "<提示>"` 恢复，不带任何参数。settings 文件里不放会过期的内容。Claude Code 仍然另起副本时，副本接替原会话的位置（见 3.3、4.2） |
| D5 | 在后台会话里，`auto` 启动器会判成 `orca-tab`，因为继承来的 Orca 标志总是存在（读代码得出）。 | `launchers.py`（`choose`） | 设了 `CLAUDE_JOB_DIR` 的地方，Orca 标志不算（见 4.1） |
| D6 | 工作区从没被信任过时，`claude --bg` 会直接拒绝（`Workspace not trusted. Run claude in <dir> once and accept the trust prompt, then retry.`），`doctor` 却报告就绪。 | `doctor.py` | 新增必需检查 Workspace trust，读取信任记录（见 12.7） |
| D7 | `orca-tab` 启动器要求项目是 Orca 已知的工作区（否则 `selector_not_found`），`doctor` 没有指出这一点。 | `launchers.py`（`orca-tab`）、`doctor.py` | `doctor` 把它列为一条警告，写明没有检查；启动器的报错和通知都写出原因和办法（见 3.7、12.7） |
| D8 | 因为环境原因（工作区未信任、Orca 不认识这个工作区）派生失败时，会被记成 Asterism 自身的问题。 | `launchers.py` | 归为环境条件：不留记录，通过命令输出和发给 `assistant` 的通知告诉用户（见 3.7） |
| D9 | 每次派生失败都会留下一条 `retired` 登记，信件仍留在 new 里，之后的投递会反复重试（重试是读代码得出的）。 | `courier.py` | 失败的拉起不留登记。重试的间隔一次比一次长，到 `spawn_max_attempts` 次为止；`asterism session retry` 重新开始。（此后投递员不再停止，见 3.7。） |
| D10 | `hr sync` 把 `claude agents` 的 `blocked` 状态一律当成卡在权限提示上；实测中回合结束时说"做不下去"的会话也是 `blocked`，并没有权限提示（误报是读代码得出的）。 | `hr.py` | 通知只转述列表里写的内容（`state`、`status`、`waitingFor`），不再说是权限提示（见第 6 节） |

重新验证中另外看到的【实测】：`claude --bg` 返回后 `claude agents --json` 确实立刻列出了会话，但先绑定真实 ID 的是会话自己的 `SessionStart` hook；用 `claude-bg` 完整走一遍投递、确认、回复、关闭用了 12 秒；停掉再不带参数恢复的唤醒沿用了原 ID；后台 manager 经 `auto` 委派时拉起的是 `claude-bg`，尽管它的环境里带着另一个终端的 Orca 标志；3.3 的三条送信路径都出现了（`Stop` hook 的 `decision: block`、`asyncRewake` 等信进程、停掉再恢复）。仍未核实的：信任记录只在上层目录时 `claude --bg` 是否接受这个工作区（文档记载的规则见 12.7）、重试之间等待时间的翻倍、关闭失败、D10，以及 0.4.0 上的 `orca-tab` 和 `tmux` 启动器。

另外观察到、且符合设计的一点：回合正常结束时，交付给该会话的信件会自动确认，即使会话被告知不要确认。

### 9.2 重新验证中的新发现

下面这些是 2026-12-31 重新验证 0.4.0 时发现的。那次运行中没有一条导致任务中断。这五条此后都已在代码里修复，修复用替身测试过，还没有一项用真实会话跑过。

| # | 发现 | 位置（0.4.0） | 修复：已在代码里，尚未重新验证 |
| --- | --- | --- | --- |
| N1 | 潜在竞态，没有触发。回合结束时登记先被标为 `closed`，分离进程两到三秒后才执行 `claude stop`【实测这段间隔】。这段时间里到达的信会让投递员去恢复一个仍在运行的会话，从而让 Claude Code 另起副本；已排定的关闭也不复查会话是否又被启用（后果是读代码得出的）。 | `hooks.py`（先标关闭再排定关闭）；`courier.py`（恢复已关闭的会话）；`launchers.py`（`do_close`） | 增加 `closing` 状态，投递员既不给它投信也不恢复它；`Stop` hook 在投递员的锁里做决定；排定的关闭在登记册的锁里复查，会话被重新启用时什么都不停；关闭之后紧跟一遍投递；`claude agents --json` 仍把会话列为有进程时不恢复它（见 3.3、3.5） |
| N2 | 需要等待的信每一遍投递都往日志写一行 `deliver ... wait`，监视器开着时日志会无限增长。assistant 那一行写的原因（会话上限）是错的：实际上是没有登记任何 assistant 会话。 | `courier.py` | 等待只在开始时和原因变化时写入日志。assistant 的等待写的是这个岗位没有打开的会话（见 3.2） |
| N3 | 失败的拉起会在 `.asterism/run/` 里留下它的 `settings-<令牌>.json`，与 3.7 “什么都不留下”的说法不符。 | `launchers.py` | 这个文件和登记一起删掉，始终没有启动的拉起也一样；`hr sync` 清掉早先版本留下的（见 3.7） |
| N4 | 手工执行 `asterism session spawn --launcher orca-tab` 失败后，整个岗位被暂停并通知 assistant，尽管这个岗位自己的启动器不会遇到这个原因。 | `launchers.py`（`_failed`） | 手工运行的启动不计数：不暂停，不通知（见 3.7） |
| N5 | 外观瑕疵：`SessionEnd` 运行后 `closed_reason` 从 `task finished` 变成 `other`；被停掉的会话会留下 `wait-<会话>.json`；带首条提示拉起的会话会有不到一秒被登记为 `idle`。 | `hooks.py` | `closed_reason` 保持不变，`SessionEnd` 的原因另存为 `end_reason`；会话关闭时删掉等信进程的标记，等信进程收到 SIGTERM 时也会自己删；带提示启动的会话，`SessionStart` 不改它的忙闲（见 3.1、3.5、3.7） |

同一次改动里新增的内容，用替身测试过，用真实会话则【未核实】。列在这里，方便下一次真实会话运行逐条验证：

- 永不停止的重试、翻倍到 `spawn_max_attempts` 次为止的等待，以及恢复不了的会话被退役（见 3.7）。
- 改用 `claude-bg` 顶替，以及两种没有触发过的“启动器自身失败”的识别方式：Orca CLI 的 `runtime_unavailable`，和没有 server 的 tmux（见 3.7）。
- `claude agents --json` 是否足够快地把刚停掉的会话显示为没有进程，好让紧接着的恢复进行（见 3.3）。
- 自动启动的监视器：由 hook 启动的监视器在那个会话结束后是否还活着，以及是否恰好只有一个在跑（见 3.8）。
- 拒绝而不是弹提示：后台会话里的 `permissions.denyInsteadOfPrompting`、`PermissionRequest` hook 的 `deny`，以及 `orca-ide orchestration check` 的放行规则（见第 6 节）。
- `hr sync` 通知里 `waitingFor` 的文档取值（见 6.3），以及 `doctor` 按仓库根目录判断信任的规则（见 12.7）。

### 9.3 不用 `/bg` 和 `/clear` 的 assistant

2026-12-31 在开发机上（Claude Code 2.1.352、Orca 1.4.326）试的，是在实现第 5 节的过程中做的：用一个一次性测试项目，所有会话都用 `claude-haiku-5-5`；一共 12 次会话启动（恢复和副本都算），同时存活最多 2 个，会话放在专门为此建的 tmux 窗格和一个 Orca 标签页里。这也是 0.5.0 版第一次用真实会话运行。条目接着上面那张表的编号。

| # | 问题 | 结果 |
| --- | --- | --- |
| 21 | 用户离开时、会话被停掉时，`claude attach <短 ID>` 做什么、返回什么？ | 每种情况都返回 0【实测】。`Ctrl+Z` 直接回到 shell。在空输入框里按 `←`、敲 `/exit`、连按两次 `Ctrl+C`，都先进到 agent view（它列出这台机器上所有的后台会话），在那里再连按两次 `Ctrl+C` 才回到 shell；每种情况下会话都继续运行，不触发 `SessionEnd`。会话被外面停掉（`claude stop`）时，`claude attach` 在一秒内打印 ``Session <id> has exited — run `claude attach <id>` to resume it.``，返回 0。所以退出码分不出任何情况（见 5.3）。 |
| 22 | 接入一个已经停掉的会话，会不会把它恢复？ | 会【实测】：`claude attach <短 ID>` 大约两秒内在原 ID 下把会话重新启动（`SessionStart`，来源 `resume`）。 |
| 23 | 在交互会话里敲 `/bg`，它的 ID 和登记会怎样？（第 10 条） | 会话 ID 保不住【实测】。交互会话结束（`SessionEnd`，原因 `prompt_input_exit`），终端打印 `backgrounded · <短 ID>` 后回到 shell，一个新 ID 的后台会话启动（`SessionStart`，来源 `fork`）。`--plugin-dir` 被带了过去，所以插件的 hook 在新会话里照常运行。这个后台任务的 `state.json` 用 `movedFromSessionId` 记着它来自哪个会话。Asterism 当时把新会话登记成了 `assistant` 的又一个会话，这样未结任务会留在已经结束的那个会话名下（这一点是读代码得出的）；现在新会话接替那个会话的位置（见 4.4、5.5）。这一点用替身测试过。 |
| 24 | `SessionEnd` 给出的 `reason` 是什么？ | 用 `claude stop` 停掉后台会话时是 `other`；交互会话的终端被关掉时（用 `orca terminal close` 关掉 Orca 标签页）也是 `other`；敲 `/bg` 时是 `prompt_input_exit`【实测】。`/exit`、`Ctrl+D`、`/clear`、`/resume` 和登出没有试。 |
| 25 | 从正在运行的交互会话复制出来的副本，能当 `assistant` 用吗？ | 能【实测】。`claude --bg --resume <ID> --fork-session` 加上 `--name`、`--model`、`--plugin-dir`、`--settings`，启动了一个新 ID 的后台会话（`SessionStart`，来源 `fork`）：它带着完整的对话，加载了插件，通过拉起令牌完成登记，并回答了第一条提示。原会话继续在它的终端里运行。 |
| 26 | 以交互方式开始的会话，进程没了之后能不能在原 ID 下到后台继续？要带哪些参数才能重新加载插件？ | 能，把参数带上就行【实测，两次】：`claude --bg --resume <ID>` 加上 `--name`、`--model`、`--plugin-dir`、`--settings`，在原地、原 ID 下把会话作为后台会话继续（设置了 `CLAUDE_JOB_DIR`，`SessionStart` 的来源是 `resume`），插件加载了，没有另起副本。这和本来就是后台会话的情况不同，那种会话带任何参数都会另起副本（第 4 条）。不带参数没有试。 |
| 27 | 很长的 hook `timeout` 会不会被接受，等信进程是否活着？（第 3 条） | `timeout: 86400` 被接受了：等信进程在 `SessionStart` 和 `Stop` 时启动并一直在【实测，只覆盖运行的那几分钟；没有等满一天】。信到达大约一秒后，它唤醒了一个空闲的后台会话，也唤醒了一个空闲的交互会话；第 3 条里缺的正是交互会话这一种。Claude Code 把等信进程输出的文字作为标题是 `Stop hook feedback` 的任务通知交给模型，并且会为它触发 `UserPromptSubmit`。 |
| 28 | 有人接入着的后台 `assistant`，用“停掉再恢复”唤醒行不行，用户会不会被留在原地？ | 行【实测】：投递用了 1.2 秒，报告 `woken`；会话 ID 没变（`SessionEnd` 是 `other`，`SessionStart` 是 `resume`，然后是带着那封信的 `UserPromptSubmit`）；`asterism assistant start` 在两秒内重新接入了它。 |
| 29 | 交互会话能不能证明某个 Orca 终端是它自己的，能不能通过它被唤醒？ | 能【实测】。在 Orca 终端里启动的会话，`claude` 和它上面的 shell 都在这个终端上，都带着 `ORCA_TERMINAL_HANDLE`；启动这个 shell 的进程 `orca-terminal-host` 没有这个变量。`SessionStart` 时记下的句柄，就是 `orca terminal create` 返回的那个。`orca terminal show --json` 给出 `handle`、`connected`、`orphaned`、`agentIdentity`，不给会话 ID，也不给进程。杀掉等信进程之后，这个会话被 `orca orchestration send` 唤醒：Orca 敲入它的检查命令，会话运行了它并确认了任务，是在 `auto` 模式下，没有弹提示。各种拒绝的情形（继承了句柄的 tmux 窗格、已经变了的终端）用替身测试过。 |
| 30 | 在终端里运行 `claude --resume <会话ID> "<提示>"`，能不能把提示送给正在运行的后台会话？ | 能【实测】：它打印 `Sent your prompt to the background session (<短 ID>); opening it…` 并接入；提示在同一个进程里作为 `UserPromptSubmit` 到达，会话正忙时等到这一轮结束。离开时返回 0。两个终端可以同时接入同一个会话。 |
| 31 | 用户的提示如果是作为信到达的，会话会照着做吗？ | 不会【实测，一次，用的是 `claude-haiku-5-5`】：会话告诉用户有这样一段文字作为 hook 输出到达，没有照着做，并请用户直接告诉它。所以移交期间敲的提示由 `asterism assistant start` 作为提示带过去（见 5.4），信只是请会话把这段文字给用户看。 |
| 32 | 从终端启动 `claude --bg` 时，信任提示是怎么出现的？ | Claude Code 就在这个终端里显示它（“Accessing workspace: ... No, exit / Yes, I trust this folder”）【实测】。拒绝后它打印 `Claude Code didn't start because this folder isn't trusted.` 并以 1 退出，没有任何会话。接受的情况没有试；所有运行里都没有接受过信任提示。 |
| 33 | 到上限时的移交要多久？ | 三次运行里，接任者的 `SessionStart` 在它启动后 0.3 到 0.4 秒到达，前任在移交开始后 0.5 到 0.55 秒退役并被停掉【实测】。接任者告诉了用户它已接管，并读了交接内容。在这半秒里提交的一条提示被前任的 hook 拒绝，由 `asterism assistant start` 作为提示带给了接任者，接任者照着做了。在计划延迟期间敲的提示让移交取消，提示被正常处理。 |
| 34 | 0.5.0 版第一次用真实会话运行，能用吗？ | 后台的 `assistant` 启动了，登记在它真实的 ID 名下，也作了回答。监视器自己启动了。有一个缺陷，见下。 |

**这次运行里发现并已修复的 0.5.0 缺陷。** 不带提示被重新启动的会话没有等信进程，比如对一个停掉的会话执行 `claude attach`。`SessionStart` 时等信进程和登记会话的那个 hook 同时运行；等信进程看到会话还是 `closed`（那是停掉的进程留下的状态），马上就放弃了。现在它等的是自己这个进程完成登记（见 3.3）。带着信恢复的会话不受影响，因为那一轮结束时会再挂一个等信进程。

**仍未核实的。**

- 等信进程活满一天，以及到了 `timeout` 时 Claude Code 怎么处理。
- 通过 `asterism assistant start` 接受信任提示。
- 在 Orca 里运行 `asterism assistant background`：为新界面开出的标签页（tmux 窗口那一种看到过）。
- 失败的移交，以及执行移交的进程没了之后由 `asterism hr sync` 收尾。
- 进程被杀掉而没有 `SessionEnd` 的会话，以及 Claude Code 不在原地继续而是另起副本的情况。
- 修复之后的 `/bg`：`SessionStart` 运行的那一刻，`state.json` 里是否已经写着它来自哪个会话。
- supervisor 在大约一小时后停掉空闲的后台 `assistant`【文档：agent-view、`claude daemon --help`】，以及信把它恢复。
- `/exit`、`Ctrl+D`、`/clear`、`/resume` 和登出时的 `SessionEnd`。
- 9.2 里列为未核实的内容全部照旧：这次运行没有启动任何岗位会话。

## 10. 没有实现的部分

- 往终端里敲键：仍然不做，而且 `/bg` 和 `/clear` 已经用不着了，见 5.6。
- 用普通 `claude` 打开的 `assistant`，一启动就不经请求地转成后台会话：这件事在 `assistant` 运行 `asterism assistant background` 时做，或者在它的进程结束而还有事没办完时做（见 5.5）。用户选了在哪个会话里打字，不会在他们眼前把它换走。
- 在 Orca 和 tmux 之外替 `assistant` 开窗口：普通的终端模拟器里脚本开不了窗口；会话会说明用哪条命令打开它（见 5.5）。
- 唤醒普通终端里、等信进程已经不在的 `assistant`：它的信等下一次提示（见 3.3）。
- 带走移交期间所敲提示里的附件：只保留并转交文字（见 5.4）。
- 替无人值守的会话批准任何东西：权限提示只会被拒绝，从不以批准作答（见 6.2）。岗位会话能做什么由用户决定，写在 `.asterism/claude-settings.json` 或 Permission mode 列里。
- 工作区未信任时的顶替，以及代为接受信任提示：只有用户能做（见 3.7、12.7）。
- 恢复时的顶替：会话由当初启动它的启动器恢复。因为自身原因恢复不了的会话会被退役并换成新的（见 3.7）。
- 拉起之前先检查 Orca 是否在运行、是否认识这个项目：那等于白白执行一次 Orca CLI；拉起本身就能发现，届时由 `claude-bg` 顶上（见 3.7）。
- `inotify`：用轮询代替，见 1.2。
- systemd 单元的安装和启用：只给模板 `systemd/asterism-monitor@.service`。监视器的运行并不需要它：有事可做时监视器会自己启动（见 3.8）。
- Codex 等其他智能体作为岗位会话的运行时：需求没有要求。
- 发布到 claude.ai：`bin/` 目录在那里不被接受。目前不打算发布到那里。（插件图标已经有了：`assets/asterism-icon.png`，在 `plugin.json` 里引用。）
- 报告里的自由文本字段：决定不做，见 11.3。
- 提交前先查有没有相同报告编号的 Issue：那等于在用户确认之前就向 GitHub 发了请求。
- 给提交的 Issue 加标签：仓库里没有这个标签，或者提交者没有设标签的权限时，`gh issue create --label` 是否可用【未核实】。改为让标题以 `[report]` 开头。
- 记录“关闭失败”和“解析不了的信件文件”：见 11.4。后者照旧被悄悄跳过，没有可以挂记录的出错路径。

## 11. 快速 Issue：报告 Asterism 自身的问题

需求于 2026-12-30 补充，原话是：“考虑补充快速 Issue 功能，如果出现问题，不包含隐秘信息对当前仓库进行快速Issue提交功能，是否提交和发送取决于用户”。“当前仓库”指 Asterism 自己的仓库，所以这个功能报告的是 Asterism 自身的问题（hook 报错、投递员或邮箱出错、会话拉不起来），不是使用 Asterism 的那个项目里的问题。实现在 `lib/asterism/issue.py`。

本节的【文档】还包括开发机上 GitHub CLI 2.104.0 的 `gh issue create --help`、`gh help environment`、`gh help exit-codes` 的输出（2026-12-30 查阅）。开发期间没有提交过任何 Issue，没有运行过真实的 `gh issue create`，也没有打开过浏览器。

### 11.1 现成手段

| 手段 | 是否采用 | 理由 |
| --- | --- | --- |
| `gh issue create --repo <主机/所有者/仓库> --title <标题> --body-file -` | 采用，用于发送 | 用的是用户自己的 `gh` 登录，Asterism 不保存任何凭据。`--body-file -` 从标准输入读正文【文档】，所以给用户看的文本就是发出去的文本，中间不经过文件。帮助里对 `--title` 和 `--body` 的说明是“Will prompt for one otherwise”【文档】；这里两个都给，另外设置 `GH_PROMPT_DISABLED` 关掉交互提示【文档】。`GH_NO_UPDATE_NOTIFIER` 关掉 gh 自己的版本检查【文档】。退出码 4 表示需要登录【文档】 |
| `gh issue create --web` | 不采用 | 帮助里写的是“Open the browser to create an issue”【文档】。页面是靠地址预填的，所以一打开，标题和正文就已经到了 GitHub，这时用户还没有点提交。它还需要桌面浏览器 |
| 预填的新建 Issue 地址 `/issues/new?title=...&body=...` | 不采用 | 同上：打开就是发送。文本还会留在浏览器历史里。地址长度有上限，具体数字没有查【未核实】 |
| GitHub issue 表单 `.github/ISSUE_TEMPLATE/*.yml` | 采用，只用于手动提交 | 表单规定的是人在浏览器里填什么；带标题和正文的 `gh issue create` 不经过它。`problem-report.yml` 给没有 `gh` 的用户用：提醒不要贴隐秘内容，接收粘贴的报告，带一个必选的确认框。GitHub 实际怎么渲染【未核实】 |
| 用 `gh api` 调 issues 接口 | 不采用 | 同一个请求，参数检查更少，没有好处 |
| ABRT（Fedora 的崩溃报告工具） | 不采用 | 开发机上装了 `abrt-cli` 和它的 Python 钩子（`python3-abrt-addon`）【实测】。它收集的是整个系统的崩溃，有自己的 `report` 命令【文档】；报到哪里没有查【未核实】，总之不是我们的 GitHub 仓库。也不是每个 RPM 系统都装了它 |
| 密钥扫描工具（gitleaks、trufflehog、detect-secrets） | 不采用 | 开发机上一个都没装【实测】，Python 标准库里也没有，而 Asterism 不安装任何东西。脱敏用的模式参照了这类工具要找的令牌格式 |
| 标准库：traceback 对象、`platform`、`pwd`、`socket.gethostname`、`ast` | 采用 | 栈帧从 traceback 对象里读（文件、行号、函数）。`platform` 给出 Python 版本、内核版本和机器类型。`pwd` 和 `socket.gethostname` 给出脱敏要找的名字。`ast` 用来确认函数名是真的。`platform.node()` 和 `uname -n` 就是主机名，`uname -v` 里可能带着编译内核的那台主机，这几样都不进报告。`socket.getfqdn()` 会查 DNS，从不调用 |
| Claude Code 的权限规则（给 `Bash(asterism issue send*)` 加 `ask` 或 `deny`） | 不采用 | 见 11.2 |

### 11.2 由用户决定：起草在本地，发送要用户本人在终端里

难点在两件事：

- `.asterism/claude-settings.json` 放行了 `Bash(asterism *)`，智能体调用任何 `asterism` 子命令都不会弹确认。如果有一个子命令能发送，它就会在没人同意的情况下发出去。
- 打开预填的新建 Issue 页面，标题和正文就随地址发出去了。打开就是发送，所以这一步也必须是用户自己的动作。

由 Claude Code 启动的命令是什么样，开发机上 Claude Code 2.1.352 的情况【实测，在 Orca 里一个交互会话的 Bash 工具中】：

- 标准输入、标准输出、标准错误都不是终端；
- 没有控制终端：打开 `/dev/tty` 失败，错误是 `ENXIO`；
- 环境里有 `CLAUDECODE`、`CLAUDE_CODE_SESSION_ID`、`CLAUDE_CODE_ENTRYPOINT`、`CLAUDE_PID`；
- 祖先进程里有一个名叫 `claude` 的进程。

启动这个会话的那个 Orca 终端自己的 shell 里，这四个变量一个都没有【实测，读它的 `/proc/<pid>/environ`，只看变量名】。它们是 Claude Code 给自己启动的东西设的，所以在终端里敲命令的人不会因为它们被拒绝。

考虑过的做法：

| 做法 | 结论 |
| --- | --- |
| 发送命令允许智能体调用，用 Claude Code 的权限确认（`ask` 规则）当作用户的同意 | 否决。确认框显示的是命令行，不是报告的文本。规则要写在 `.asterism/claude-settings.json` 里，这个文件只有岗位会话加载，`assistant` 不加载，而且 `asterism init` 不会改写早先初始化过的项目里的这个文件。在自动答复确认的权限模式下，做决定的也不是用户 |
| 打印一条 `gh issue create` 命令让用户粘贴 | 不作为主要途径。正文在“看过”和“发送”之间要放在文件里，什么都可能改动它，命令也很长。没有 `gh` 时的手动提交其实就是这条路 |
| `gh issue create --web` 或预填地址 | 否决：打开就是发送 |
| 起草在本地，智能体可以调用；发送是一条只为坐在交互终端前的人运行的命令，用户看完文本后输入一次性确认码 | 采用 |

`asterism issue send [编号]` 的步骤：

1. 环境里有 `CLAUDECODE`、`CLAUDE_CODE_SESSION_ID`、`CLAUDE_CODE_ENTRYPOINT`、`CLAUDE_PID`、`CLAUDE_JOB_DIR`、`CLAUDE_PLUGIN_ROOT`、`CLAUDE_PROJECT_DIR`、`ASTERISM_SPAWN`、`ASTERISM_SESSION` 中任何一个，就拒绝。前四个是实测到的。`CLAUDE_JOB_DIR` 是后台会话的标志（见 5.1）。`ASTERISM_SPAWN` 是 Asterism 拉起每个岗位会话时设的（见 4.2）；`ASTERISM_SESSION` 是它在 0.3.0 版里的名字。`CLAUDE_PLUGIN_ROOT` 和 `CLAUDE_PROJECT_DIR` 只出现在 hook 命令里【实测，第 9 节第 16 条】。
2. 标准输入和标准输出不都是终端，就拒绝。
3. 祖先进程里有 `claude` 进程（从 `/proc` 读），就拒绝。在 Bash 工具里起一个伪终端、再把环境里的标志去掉，会被拦在这一步【实测，对着 `gh` 的替身】。
4. 打印完整的标题和正文，以及它们要去的仓库。
5. 要求输入一个四位数的确认码，每次运行都不同。输入别的内容，包括空行，都是取消。
6. 到这里才运行 `gh issue create`，通过管道交给它的就是刚才打印的那个字符串。

没有任何参数、环境变量或配置项可以跳过其中一步。`ASTERISM_GH_BIN` 只是指定 `gh` 可执行文件，测试用它换成替身。MCP server 没有能发送的工具，hook 也不发送。

没有安装 `gh` 时，命令打印文本和不带任何参数的地址 `https://<主机>/<所有者>/<仓库>/issues/new/choose`，这个地址不携带任何内容，由用户把报告粘贴过去。`gh` 没有登录时（退出码 4）什么都不提交，并提示用户自己运行 `gh auth login`。

这能保证什么，不能保证什么。任何 `asterism` 命令、hook、MCP 工具都不会在用户不在场的情况下让报告数据离开本机。它挡不住以用户身份运行的进程伪造终端：tmux、`expect`，或者新开一个 Orca 终端再往里敲键，都能通过这些检查。这些办法每一个都要用到 `asterism` 以外的命令（`Bash(asterism *)` 规则不放行），还要往终端里敲键（Asterism 从不这样做，见 5.6）；skill 文档里也明文禁止。被允许随意运行 `gh` 的智能体不通过 Asterism 也能提交 Issue，那归 Claude Code 的权限管，不归这个工具管。

已知一种误拒：一个 tmux 服务最初是在 Claude Code 会话里启动的，那么它里面的 shell 会继承这个服务的环境，包括那些标志。换一个终端运行即可。

### 11.3 不含隐秘信息：先白名单，后脱敏

**第一层是白名单。** 报告只由下面这些字段拼成，没有别的：

| 字段 | 来源 | 允许的取值 |
| --- | --- | --- |
| 组件 | 记录它的出错路径，或 `--component` | 固定列表之一：`hook:<事件>`、`launcher:<名称>`、`cli:<子命令>`、`courier`、`monitor`、`mailbox`、`registry`、`hr`、`assistant`、`lifecycle`、`table`、`mcp`、`other` |
| 类别 | 出错路径，或 `--symptom` | 固定列表之一，例如 `unhandled-exception`、`spawn-failed`、`mail-not-delivered` |
| 错误类型 | 异常的类 | 内置异常、`asterism.core.AsterismError`，或十来个点名的标准库异常 |
| errno | `OSError.errno` | `errno.errorcode` 里的名字，例如 `ENOENT` |
| 退出码 | 失败的外部命令 | -255 到 255 的整数 |
| 调用栈 | traceback 对象 | 每一帧：Asterism 包内或 Python 标准库内的文件（相对路径）、行号、该文件里确实定义了的函数。其他帧只计数 |
| 出现次数 | 记录上的计数器 | 整数 |
| Asterism、Python、Claude Code 的版本 | `core.VERSION`、`platform`、`claude --version` | 数字和点；Python 版本可以以 `a1`、`rc2` 或 `+` 结尾 |
| 操作系统 | `/etc/os-release` 的 `ID` 和 `VERSION_ID` | 固定列表里的发行版，否则是 `other`；版本只能是数字和点 |
| 内核和机器类型 | `platform.release()`、`platform.machine()` | 内核版本开头的数字部分，例如 `7.3.10-300`；固定列表里的架构 |
| 是否在 Orca 里、是否在 tmux 里、默认启动器、MCP 开关 | 环境和 `config.json` | 是或否；列表里的启动器名；开或关 |

永远不进报告的：异常的消息、信件（正文、主题、编号）、任务内容、对话转录、会话 ID、岗位名（增设的岗位可能用项目的名字命名）、路径、项目名、环境变量的值、主机名、用户名、邮箱地址、时间戳、外部命令的输出。

记录的时候就只留这些字段，所以 `.asterism/issues/` 里也没有自由文本。但磁盘上的记录仍然不被信任，因为任何会话都能往那里写文件。渲染报告时每个值都重新检查一遍：

- 不在列表里的组件或类别变成 `other`；
- 异常类型必须能在 `builtins` 里找到，或者在固定集合里；
- 栈帧的文件必须存在于已安装的包或标准库里，函数必须是这个文件里定义的（用 `ast` 解析该文件来确认）；
- 版本必须符合格式；不合格的一律换成 `unknown` 之类的固定词。

测试里把一条已存的记录的每个字段都改写成隐秘内容，再确认它们没有一个出现在文本里。

没有自由文本字段。没被记录下来的问题用 `asterism issue draft --component <列表中的一项> --symptom <列表中的一项>` 描述。用自己的话写的说明，应该在 Issue 提交之后由用户自己写到 Issue 里。

**第二层是脱敏**，对拼好的标题和正文整体做一遍，顺序如下：

1. 私钥块：从 `-----BEGIN ... PRIVATE KEY-----` 到对应的结束行；没有结束行就到文本末尾；
2. 任何带 URL 协议头的内容（`协议://...`），连同其中的凭据；
3. 已知格式的令牌：GitHub（`ghp_`、`gho_`、`ghu_`、`ghs_`、`ghr_`、`github_pat_`）、Anthropic（`sk-ant-`）、其他 `sk-` 密钥、GitLab、Slack、AWS 访问密钥 ID、Google API 密钥、npm、Hugging Face、Stripe、JSON Web Token，以及 `Bearer`、`Basic` 后面的值；
4. `名字=值` 或 `名字: 值` 里的值，只要名字里含有 `token`、`secret`、`password`、`api_key`、`access_key`、`private_key` 或 `credential`；
5. 邮箱地址；
6. 本项目的根路径及其下的一切，然后是家目录及其下的一切；
7. 按整词、不分大小写：项目目录名、登录名、密码数据库里的真实姓名、主机名及其短名。短于三个字符的名字跳过，几个不指向任何人的名字（`localhost`、`fedora`、`root` 之类）和工具自己的名字也跳过；
8. 其余的绝对路径、IPv4 地址、UUID、32 位以上的十六进制串，以及任何连续 40 个以上由字母、数字和 `+/_=-` 组成的串。

每处命中都换成 `[redacted:<种类>]`。之后，凡不是可打印 ASCII 或换行的字符都换成 `?`，这样终端上显示的就是实际发出的内容；`@` 换成 `(at)`，这样报告不可能通知到任何 GitHub 账号。脱敏只在本地读取本机的名字（`pwd`、`socket.gethostname`、`/etc/hostname`），不访问网络。正常的报告里它什么都找不到；一旦真的替换了东西，`draft` 会说明，因为那意味着第一层漏了东西。

它的局限正是它排在第二层而不是第一层的原因：它认识本机的名字，不认识别的机器的名字。前面没有协议头的内部主机名认不出来。

**用户看到的是最终文本。** `draft` 和 `show` 会打印它。`send` 从校验过的记录重新渲染一遍，打印出来，再把同一个字符串通过管道交给 `gh`。

### 11.4 问题在哪里被记录

| 出错路径 | 记录为 |
| --- | --- |
| `asterism <命令>` 下任何地方抛出的、不是 `AsterismError` 的异常 | `cli:<命令>`，`unhandled-exception`。调用栈照旧打印，后面多一行给出报告编号 |
| hook 处理器：意外的异常，或者被 hook 吞掉的 `AsterismError` | `hook:<事件>`，`unhandled-exception` 或 `error` |
| `launchers.spawn` 和 `launchers.resume`：外部命令失败，或者 Orca 没有返回句柄，而且原因不是环境条件（见 3.7） | `launcher:<名称>`，`spawn-failed` 或 `resume-failed`，带退出码 |
| `launchers.wake`：`orca orchestration send` 失败 | `launcher:<名称>`，`wake-failed`，带退出码 |
| `hr.sync`：会话过了 120 秒还是 `starting`，没有进程，`claude agents --json` 里也没有它 | `launcher:<名称>`，`session-never-started` |
| `courier.sweep_acks`：一封信投递满 `max_attempts` 次后被放弃 | `courier`，`delivery-gave-up` |
| 监视器循环捕获到 `AsterismError` | `monitor`，`error` |

不记录的：有人敲的命令抛出的 `AsterismError`（信件编号写错是调用者的错，不是 Asterism 的问题）；因为环境而失败的启动，即工作区未信任、项目不是 Orca 已知的工作区、命令不存在、启动器的程序没在运行（见 3.7）；关闭失败（关闭一个已经退出的会话本来就会失败；没有观察过真实会话【未核实】）；管道断开。

状态存在 `.asterism/issues/reports.json`，写入时加文件锁：

- 每个不同的问题一条记录。编号是对 Asterism 版本、组件、类别、各异常类型及其栈帧、退出码做 SHA-256 后取前十位十六进制。同一个问题再次出现只加计数。
- 最多 20 条。存满时先丢已提交的，再丢最早的、没人起草过的问题，草稿最后才丢。一条记录最多保留 3 个串联的异常，每个 25 帧。
- 一条记录先是 `recorded`（已记录），然后是 `drafted`（已起草：补上环境信息，用户可以审阅），最后是 `sent`（已提交，带 Issue 的 URL）。提交之后再次出现的问题只计数，不再提示。
- 目录里自带一个内容为 `*` 的 `.gitignore`，所以在这个功能出现之前就初始化过的项目里它也会被忽略。新项目的 `.asterism/.gitignore` 里也加了 `issues/`。
- 记录这个动作从不抛异常。出错路径不能因为它再出一次错。

为了让记录下来的问题被看到：命令崩溃时会在标准错误里说明；有没人看过的问题时，`assistant` 在 `SessionStart` 收到的岗位说明里会多一行。真实会话里这两处是否显示【未核实】。

### 11.5 目标仓库

目标每次都从插件自己的 `.claude-plugin/plugin.json` 的 `repository` 字段读取（`https://<主机>/<所有者>/<仓库>`）。传给 `gh` 时写成 `--repo <主机>/<所有者>/<仓库>`，带上主机，这样 `GH_HOST` 改不了它；交给 `gh` 的环境里还去掉了 `GH_REPO`。改了清单的复刻仓库会报告给它自己。清单里没有可用的 `repository` 时，起草和发送都会报错退出。

`plugin.json` 现在声明了 `network.hosts: ["api.github.com"]`。这是 `gh` 访问 github.com 上的仓库时预计要连的主机；开发期间没有发出过请求，所以没有观察到【未核实】。`claude plugin validate` 接受这个字段，并把该主机列为已声明【实测】。除了用户确认之后的 `gh issue create`，没有别的东西会访问它。

### 11.6 入口

- 命令行：`asterism issue list|draft|show|send|discard`。
- skill：`skills/asterism-issue/SKILL.md` 告诉智能体先起草，再把发送命令交给用户，以及哪些事绝不能做。
- MCP：`issue_list` 和 `issue_draft`。它们不需要岗位身份。没有能发送的工具。
- 测试：`gh` 用替身 `tests/stubs/gh`，通过 `ASTERISM_GH_BIN` 指过去。用户的终端由标准库 `pty` 的伪终端代替。

## 12. doctor：“就绪”是什么意思

`asterism doctor` 在拉起任何真实会话之前回答一个问题：Asterism 的预期行为能不能在这台机器、这个项目里运行？第 9 节的那些行为只有在前提条件成立的地方才验证得了，所以判断前提是否成立的这条命令必须可靠，而且不能惊动任何东西。实现在 `lib/asterism/doctor.py`。`asterism init` 做完之后会运行同样的检查并打印摘要；它的退出码还是它自己的（只有岗位表有问题时才非零）。

### 12.1 只读，只看本机

- 它不改动任何东西：不写文件，不安装，不启动服务，不启动会话。测试会比较运行前后的项目目录【实测】。
- 它不访问网络。只运行一条外部命令 `claude --version`，和起草报告时运行的是同一条（第 9 节第 15 条）。其余的都靠在 `PATH` 里找命令或者读文件得出：`/etc/os-release`、插件自己的文件、项目里的文件、用户管理器套接字的文件类型、Orca CLI 候选文件开头的 16 KiB、从项目目录往上各级目录里的 `.git`，以及 Claude Code 自己的配置文件里的一个键（见 12.7）。
- 不执行其他任何工具，连 `--version` 也不执行。只有写明了最低版本的地方才需要版本号，而那只有 Claude Code 一处。

考察过的现成手段：

| 手段 | 是否采用 | 理由 |
| --- | --- | --- |
| `claude doctor` | 不采用 | 它检查的是“the health of your Claude Code installation”【文档：`claude --help`】。那是另一个问题：它不知道 Asterism 要求的最低版本、启动器和项目文件。开发期间没有运行过它 |
| `gh auth status` | 不采用 | 它会访问 GitHub。`gh` 只有 `asterism issue send` 用得到，而那条命令在真正需要的时候已经会报告没有登录（退出码 4，见 11.2）。没有任何开关能打开这类检查 |
| `systemctl --user is-system-running` | 不采用 | 这是向用户管理器发请求。读一下 `$XDG_RUNTIME_DIR/systemd/private`（它的套接字）的文件类型就能回答同一个问题 |
| `git check-ignore` | 不采用 | 它需要 git 和一个仓库。这里直接把 `.asterism/.gitignore` 的各行和 `init` 写的那些行对比 |
| `git rev-parse --show-toplevel` | 不采用 | 它需要 git，而 git 是可选的。仓库根目录靠读取找到：往上最近的那个含有 `.git` 的目录。`.git` 是文件时，它的 `gitdir:` 一行能区分链接的 worktree（根目录取主检出的根）和子模块（它自己就是一个仓库） |
| `rpm`、`dnf` | 不采用 | 发行版属于哪一系，从 `/etc/os-release` 的 `ID` 和 `ID_LIKE` 读 |
| `shutil.which`、`platform`、`sys.version_info`、`os.access`、`os.stat` | 采用 | 其余的问题标准库都能回答，不用运行任何东西 |
| 读 Claude Code 配置文件里的 `projects[<路径>].hasTrustDialogAccepted` | 采用 | Claude Code 就是在这里记录信任提示被接受过（见 12.7）。没有哪条命令能不启动会话就报告它 |
| 在项目里运行 `claude`，看信任提示出不出现 | 不采用 | 这会启动一个会话，而接不接受提示是用户的决定 |
| `orca worktree ps --json`，它列出 Orca 已知的工作区 | 不采用 | 这要执行 Orca CLI（见 12.4）。Orca 自己放在 `~/.config/orca` 下的文件是数据库，格式没有公开 |

### 12.2 定义

每项检查的结果是三种状态之一，附带观察到的值；不是就绪时还附带修复办法：

| 状态 | 含义 |
| --- | --- |
| `ready` | 检查通过 |
| `warning` | 能用，但有些地方的表现可能和 Asterism 开发、测试时不一样 |
| `missing` | 没有，或者不能用 |

每项检查还分必需（required）和可选（optional）。必需的意思是：在这台机器上、这个项目里，Asterism 的预期行为离不开它。

**没有任何一项必需的检查是 `missing` 时，结论就是就绪（ready）。** `warning` 从不改变结论，可选检查的 `missing` 也不改变结论。结论为就绪时 `asterism doctor` 以 0 退出，否则以 1 退出；`--json` 打印同一份报告，里面有 `ready`、`project`、`missing`、`warnings`、`optional_missing` 和检查列表。

项目按这个顺序确定：`--root` 给出的根目录，其次是 `ASTERISM_ROOT`，再其次是从当前目录向上找到的最近一张岗位表。明确指定的根目录即使里面什么都没有也照样检查。没有项目时只检查机器，可选组件保持可选，结论里会写明没有检查项目。

### 12.3 检查项

| 检查 | 是否必需 | 何时为就绪 |
| --- | --- | --- |
| Linux | 是 | 系统是 Linux |
| x86_64 | 是 | 机器类型是 `x86_64` |
| Distribution（发行版） | 否 | `/etc/os-release` 写的是 RPM 系发行版。其他情况是警告：Asterism 没有在那里运行过 |
| Python 3.9+ | 是 | 正在运行的解释器是 3.9 或更高，并且 `PATH` 里有 `python3`，因为 hook 启动的 `bin/asterism` 运行的就是这个名字。`PATH` 里的 `python3` 是另一个解释器时是警告 |
| bash | 是 | `PATH` 里有 `bash` |
| Claude Code 2.1.345+ | 是 | `claude --version` 打印的版本是 2.1.345 或更高，也就是 README 写明的最低版本 |
| git | 否 | `PATH` 里有 `git`。Asterism 从不调用它；`claude --bg` 的会话在改文件之前会进入一个 git worktree【文档】。没有时是警告 |
| Asterism plugin files（插件文件） | 是 | `bin/asterism` 可执行，`hooks/hooks.json` 和 `.claude-plugin/plugin.json` 能解析，三个模板都在 |
| Orca CLI | 有岗位会从当前环境开 Orca 标签页时 | 见 12.4 |
| tmux | 有岗位用 `tmux` 启动器时 | `PATH` 里有 `tmux` |
| GitHub CLI | 否 | `PATH` 里有 `gh`。只有 `asterism issue send` 用它 |
| systemd user session（systemd 用户会话） | 否 | `PATH` 里有 `systemctl`，并且用户管理器的套接字存在。只有监视器的单元需要它 |
| Position table（岗位表） | 是 | 存在，能解析，`asterism table check` 背后的那些检查查不出问题 |
| State directory（状态目录） | 是 | `.asterism/` 存在并且可写 |
| `config.json` | 是 | 存在，是一个 JSON 对象，每个已知的键取值有效。未知的键是警告 |
| `claude-settings.json` | 是 | 存在，是一个 JSON 对象，`env`、`permissions`、`permissions.allow` 以及（写了的话）`permissions.denyInsteadOfPrompting` 的形状正确。没有 `Bash(asterism ...)` 规则时是警告 |
| Mailboxes（邮箱） | 是 | 岗位表里的每个岗位都有 `tmp`、`new`、`cur`、`done` |
| Runtime state ignored（运行时状态已忽略） | 是 | `.asterism/.gitignore` 里有 `init` 写的那些行。不要求 `issues/`，因为那个目录自己忽略自己（见 11.4） |
| Launchers in use（用到的启动器） | 否 | 总是就绪；它列出哪个启动器打开哪些岗位 |
| Launcher fallback（启动器顶替） | 否 | 总是就绪，只有一种情况是警告：`launcher_fallback` 是 `none`，而有岗位用的不是 `claude-bg`。它列出哪个启动器会为哪些岗位改用 `claude-bg`（见 3.7） |
| Unattended prompts（无人值守时的提示） | 否 | 岗位会话拒绝本该弹出的权限提示（见 6.2）。提示被改回来时是警告，即 `unattended_prompts: ask`，或者 `claude-settings.json` 里的 `permissions.denyInsteadOfPrompting: false`：那时岗位会话会停在提示上 |
| Workspace trust（工作区信任） | 是 | Claude Code 的配置文件里有按文档规则能覆盖项目的信任记录：项目所在 git 仓库的根目录有记录，或者（不在仓库里时）项目或它上层的某个目录有记录。文件读不了时是警告；没有能覆盖的记录时是 `missing`。见 12.7 |
| Orca workspace（Orca 工作区） | 否 | 从不就绪。只有岗位会开 Orca 标签页时才列出，而且总是一条写明“没有检查”的警告。见 12.7 |
| Git repository（git 仓库） | 否 | 项目在某个 git 仓库里。不在时是警告：后台会话在那种情况下怎么做【未核实】 |

对其中几项的说明：

- 项目这一组检查的正好是 `asterism init` 建立的那些东西。文件或目录不存在时，给出的修复办法是 `asterism init`，它会建立缺的东西，不覆盖任何文件。文件存在但内容不对（岗位表有问题、配置文件解析不了、`.gitignore` 缺行）时，`init` 不会动它；修复办法里会写明要改什么。
- `core.read_json` 遇到解析不了的文件会返回默认值，所以写坏的 `config.json` 会悄悄变成默认配置，无效的 `launcher` 会悄悄变成 `auto`。`doctor` 自己解析这两个配置文件，并且如实报告这种情况。
- 是否用得到某个启动器，按投递员的办法判断：岗位表的 Launcher 列优先，其次是配置里的 `launcher`，`auto` 再看环境（见 4.1）。`doctor` 只能按它自己所在的环境解析 `auto`，并说明是哪一种环境。在 Orca 里运行报告的是 `orca-tab`；在普通 shell 里运行，或者在后台会话里运行（不管它继承了什么 Orca 标志），报告的是 `claude-bg`。
- 在 Orca 终端里运行，本身并不让 Orca CLI 变成必需。用户在 Orca 终端里打开的 `assistant` 只在它的等信进程不在时才通过 Orca 唤醒（见 3.3），没有 Orca CLI 时它的信就等下一次提示，所以什么都不会停摆。0.3.0 版及以前，这样的会话一律这样唤醒，那时这项检查在 Orca 终端里是必需的。
- 岗位的启动器用得到 Orca CLI 或 tmux 时，它们仍然是必需的，尽管失败时 `claude-bg` 会顶上（见 3.7）。就绪的意思是项目选定的启动器能工作，而不是有别的东西能替它们兜着。会由什么顶上，由 Launcher fallback 这一项说明。

### 12.4 Orca CLI 从不被执行

在 Linux 桌面上，`/usr/bin/orca` 是 GNOME 的屏幕阅读器，一个 Python 脚本，一运行就开始朗读【实测：在开发机上读过这个文件，没有运行】。Orca CLI 安装成 `orca-ide`；在 Orca 终端里，`ORCA_CLI_COMMAND` 指向 Orca 自己为它准备的垫片，垫片所在的目录排在 `PATH` 最前面【实测，Orca 1.4.326】。`core.tool("orca")` 返回 `ASTERISM_ORCA_BIN` 或 `ORCA_CLI_COMMAND` 指向的命令，两个都没设置时返回 `orca-ide`。它从不返回裸名字 `orca`，因为在 Orca 之外的 shell 里，这个裸名字就是屏幕阅读器。（0.3.0 之前它会退回到这个裸名字，所以在 Orca 终端之外运行的启动器或监视器可能启动屏幕阅读器。）

所以 `doctor`：

- 把 `ASTERISM_ORCA_BIN` 或 `ORCA_CLI_COMMAND` 指向的命令当作 Orca CLI，没有设置时用 `PATH` 里的 `orca-ide`，从不用裸名字 `orca`；
- 不执行任何候选命令。它只解析出路径，读文件的开头。带有 Orca 项目文件头、或者导入了 `orca` 包的 Python 脚本会被报告为屏幕阅读器，哪怕是变量指向的；
- 把这个结果和启动器实际会运行的命令对比。两个变量都没设置时启动器运行的是 `orca-ide`；万一它们解析成别的裸名字，`doctor` 会明说，说出这个名字在这台机器上是什么；如果 `PATH` 里有 `orca-ide`，也会一并指出。Orca CLI 是必需的时候这算 `missing`，不是必需的时候算 `warning`，因为 `asterism session spawn --launcher orca-tab` 仍然会碰到它。

靠文件内容认出屏幕阅读器只是一道防护，不是证明：换一种长相的构建就认不出来。这也是无论如何都不执行的原因。

### 12.5 就绪不说明什么

就绪说的是前提条件。它不验证第 9 节里的任何一项行为。它也不检查：

- Claude Code 是否已登录，除了工作区是否被信任之外 `claude --bg` 在这台机器上是否可用；
- Orca 应用是否在运行，Orca 是否把项目认作工作区（见 12.7），`gh` 是否已登录；
- 岗位会话是否真的会拒绝本该弹出的权限提示。这项检查报告的是项目怎么配置的；Claude Code 在后台会话里怎么对待这个配置【未核实】（见 6.2）；
- Asterism 拉起的会话所处的环境。`PATH`、`ORCA_CLI_COMMAND` 和 Orca 的那些标志读的是 `doctor` 所在 shell 的值；后台会话看到的是别的值【实测，第 9 节第 18 条】。

### 12.6 入口

- 命令行：`asterism doctor [--root <项目>] [--json]`，以及 `asterism init` 末尾的摘要。
- skill：`skills/asterism-doctor/SKILL.md`。
- MCP：没有。这些检查本来就是在任何会话存在之前运行的，没有 Bash 工具的会话用不上它们。
- 测试：`tests/test_asterism.py` 里的 `Doctor` 一组，用的还是那些替身。屏幕阅读器是一个预先放好的文件，只要有东西运行它就会留下标记。Claude Code 的配置文件也是预先放好的一份，由 `ASTERISM_CLAUDE_CONFIG` 指定；测试会检查每次运行之后它逐字节不变，输出里也没有出现它里面的其他内容。

### 12.7 工作区信任，以及 Orca 工作区

这两件事脚本都没法替用户办到，而且在真实会话那次运行里都曾让拉起失败，`doctor` 当时却报告就绪（D6、D7）。

**工作区信任。** 工作区从没被信任过时，`claude --bg` 拒绝启动会话：`Workspace not trusted. Run claude in <dir> once and accept the trust prompt, then retry.`，退出码 1【实测，第 9 节】。交互会话则是显示信任提示然后等着，而脚本启动的会话回答不了这个提示【对这几种启动器未核实；Claude Code 在新目录里就是这样启动的】。

Claude Code 2.1.352 怎么记录信任，是只靠读取弄清楚的。没有接受过任何信任提示，也没有写过任何文件：

| 事实 | 来源 |
| --- | --- |
| 记录是 `~/.claude.json` 里的 `projects["<绝对路径>"].hasTrustDialogAccepted`，布尔值 | 【实测】开发机上这个文件的 `projects` 下有 21 条，每条都有这个键。`claude` 二进制里的提示文字提到了这个键（`... set projects[...].hasTrustDialogAccepted: true in ...`），文件里没有别的键提到信任 |
| 键是解析过符号链接的绝对路径 | 【实测】凡是目录还在的键，都等于它自己的真实路径 |
| 用户正在用的项目是 `true`；用 `claude purge` 删掉的项目没有这一条 | 【实测】维护工作区是 `true`。2026-12-31 那次运行的测试项目被信任、使用、然后清除，现在没有这一条；`purge` 的 `--help` 写明它会删掉项目“在 ~/.claude.json 里的那一条” |
| 在 git 仓库里，信任记在仓库根目录上，覆盖整个仓库，嵌套在里面的 git 仓库（比如子模块）除外。在 worktree 里取主检出的根目录 | 【文档：permissions 的 “Project allow rules and workspace trust”】。与文件相符：还存在的 12 条已信任记录里，没有一条位于某个仓库根目录之下 |
| 不在仓库里时，信任记在启动 Claude Code 的那个目录上，覆盖它的子目录，嵌套在里面的 git 仓库（比如一个克隆）除外 | 【文档：同一节】 |
| 主目录的信任只在当次会话里有效，从不保存 | 【文档：同一节】加【实测】：它那一条是 `false`，二进制里的提示写着“home-directory trust is never saved” |
| 启动或重启后台会话之前，Claude Code 会检查会话所在目录的工作区信任；无法弹出对话框时，`claude --bg` 以 `Workspace not trusted` 退出 | 【文档：同一节，以及 agent-view】加【实测，第 9 节】 |
| 设了 `CLAUDE_CONFIG_DIR` 时，文件是那个目录里的 `.claude.json` | 【未核实】开发机上没有设这个变量 |

据此，这项检查按“信任记在哪个目录上”来判断。仓库根目录靠读取找到，从不运行 git（见 12.1），路径解析过符号链接：

| 找到的情况 | 状态 |
| --- | --- |
| 项目在仓库里，仓库根目录有一条 `true` 的记录 | `ready`，项目在子目录里也一样：整个仓库都被覆盖 |
| 项目在仓库里，仓库根目录没有记录 | `missing`。仓库根目录之上某个目录的记录不算数，有这样的记录时报告里会说明 |
| 项目在仓库里，仓库根目录没有记录，而根目录之下的项目目录有 | `warning`：规则不是记在那个目录上的，Claude Code 怎么对待这样的记录靠读取无法确定 |
| 项目不在仓库里，项目或它上层的某个目录有记录 | `ready` |
| 信任所记的那个目录就是主目录 | `missing`：换一个项目目录 |
| 没有任何记录能覆盖项目 | `missing`：用户在项目里运行一次 `claude` 并接受提示 |
| 文件不存在、读不了，或者不是 JSON 对象 | `warning`：无法确定 |

0.4.0 版及以前，只有上层目录有记录的情况一律是 `warning`，因为当时只从二进制里的提示文字知道这条规则。按文档记载的规则，它在仓库之外是 `ready`，在仓库之内不算数。`claude --bg` 在这两种情况下是否如文档所说，没有用真实会话试过【未核实】。

这项检查是必需的，因为每个项目都需要它：不接受提示，`assistant` 自己的会话也启动不了。`doctor` 以只读方式打开文件，沿着项目路径只看这一个键，打印的只有文件的路径和找到记录的那个目录的路径。文件里的其他内容既不打印也不保留；那里面有账号数据。它从不写这个文件，也从不接受提示：修复永远是用户自己的事。

**Orca 工作区。** `orca terminal create --worktree path:<项目>` 只对 Orca 认作工作区的项目有效；对别的项目它返回 `selector_not_found`【实测，第 9 节第 6 条】。Orca 认不认识一个项目，可以问 Orca CLI（`orca worktree ps --json`，那条报错里提到的命令），而 `doctor` 从不执行它（见 12.4）；也可以去读 Orca 自己的数据库，但格式没有公开。所以 `doctor` 不检查这一点。有岗位会开 Orca 标签页时，它列出一条 “Orca workspace” 的 `warning`，把这件事原样说明，并附上用户可以自己运行的命令。它从不是 `ready`，也不是 `missing`，因为什么都没有观察到。之后拉起真的失败时，启动器会说明原因（见 3.7）。
