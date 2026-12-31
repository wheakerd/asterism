<div align="center">

<img src="assets/asterism-mark.svg" alt="Asterism 图标：三个星号连成三角形" width="112">

# Asterism

**每个岗位，一个独立会话。**

[English](README.md) | **简体中文**

[![Version](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fwheakerd%2Fasterism%2Fmain%2F.claude-plugin%2Fplugin.json&query=%24.version&label=version&style=for-the-badge&color=0f766e)](.claude-plugin/plugin.json) [![Claude Code 2.1.345 or later](https://img.shields.io/badge/Claude%20Code-2.1.345%2B-6d28d9?style=for-the-badge)](#运行要求) [![Platform: Linux x86_64](https://img.shields.io/badge/platform-Linux%20x86__64-0369a1?style=for-the-badge)](#运行要求) [![Python 3, standard library only](https://img.shields.io/badge/python-3%20%C2%B7%20stdlib%20only-3776ab?style=for-the-badge)](#运行要求) [![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-b45309?style=for-the-badge)](LICENSE)

[![Tests](https://github.com/wheakerd/asterism/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/wheakerd/asterism/actions/workflows/tests.yml)

面向 Claude Code 的岗位制多会话 AI 工作流。岗位之间靠独立的会话和信件协作，不靠子代理。

[![在 GitHub 上给 Asterism 点 Star](https://img.shields.io/github/stars/wheakerd/asterism?style=for-the-badge&logo=github&label=star&color=f59e0b)](https://github.com/wheakerd/asterism/stargazers)

</div>

固有岗位是 `assistant`（助理）、`manager`（经理）、`supervisor`（主管）、`lead`（组长）、`staff`（员工），以及负责登记册的 `hr`（人事，自动化，不占模型会话）。岗位定义在目标项目根目录的 `POSITIONS.md` 里，可以增设。

设计依据和取舍见 [docs/design.zh-CN.md](docs/design.zh-CN.md)。

## 运行要求

- Linux x86_64。在 Fedora 45 上开发，RPM 系发行版均可。
- `python3`，3.9 或更高（只用标准库；测试在 CI 里对 3.9 到 3.15 的每个版本都跑），以及 `bash`。
- Claude Code 2.1.345 或更高（hook 输入里的 `context_window` 字段、`asyncRewake`、后台会话）。
- 可选：Orca（在新标签页打开会话）、tmux，以及 GitHub CLI `gh`（用来发送关于 Asterism 自身问题的报告）。

没有其他依赖，不需要安装任何包。

`asterism doctor` 在它运行的这台机器上检查这些要求，不改动任何东西；见[检查是否就绪](#检查是否就绪)。

## 结构

```text
bin/asterism              命令行入口；插件启用时在 Bash 工具的 PATH 里
lib/asterism/             实现（Python 标准库）
  core.py                 路径、配置、文件锁、外部命令
  table.py                岗位表的解析、校验、增设岗位
  registry.py             登记册和流水账
  mailbox.py              邮箱：发信、领取、确认、回复
  courier.py              投递员和监视器
  launchers.py            拉起、恢复、关闭、唤醒会话（claude-bg、orca-tab、tmux）
  lifecycle.py            上下文占用的计算
  hooks.py                Claude Code hook 处理器
  hr.py                   hr：登记册维护、驻守、增设岗位、hr 邮箱
  assistant.py            assistant：以后台会话打开、终端跟着它走、到上限时移交
  issue.py                快速 Issue：记录 Asterism 自身的问题、起草报告、交给用户发送
  doctor.py               doctor：对机器和项目的只读检查
  mcp_server.py           可选的 MCP server
  cli.py                  子命令
hooks/hooks.json          插件的 hook 配置（exec 形式，插件路径带空格也能用）
skills/                   14 份给智能体用的 skill 文档
templates/                默认岗位表、config.json、claude-settings.json
scripts/init-project.sh   初始化目标项目
scripts/run-tests.sh      运行测试
mcp/asterism.mcp.json     MCP 配置示例
systemd/                  监视器的 systemd 用户单元模板（不会自动安装）
tests/                    自动化测试和 claude、orca、tmux、gh 的替身
assets/                   项目图标：asterism-mark.svg，以及插件清单用的 asterism-icon.png
.claude-plugin/           plugin.json（插件清单）和 marketplace.json（把本仓库作为插件市场）
.github/                  手动提交问题报告用的 issue 表单（ISSUE_TEMPLATE/）；只用于仓库维护的：
                          测试工作流、每天记录 Star 历史的工作流和它的脚本，以及分享链接的预览图
docs/design.md            设计说明：取舍、推断顺序、真实会话验证结果（中文版是 docs/design.zh-CN.md）
```

## 安装

Asterism 是一个 Claude Code 插件，本仓库同时也是它的插件市场。装不装由你决定：装好的插件会在你的会话里加载，在没有 `POSITIONS.md` 的项目里，它的 hook 会立即返回。

一步安装，在会话里（Claude Code 2.1.275 或更高）或在 shell 里（2.1.292 或更高）：

```text
/plugin install asterism --marketplace wheakerd/asterism
claude plugin install asterism --marketplace wheakerd/asterism
```

也可以先添加插件市场，再从中安装：

```text
/plugin marketplace add wheakerd/asterism
/plugin install asterism@asterism
```

不想安装的话，可以从克隆的仓库按会话加载：

```bash
claude --plugin-dir /path/to/asterism
```

由 Asterism 拉起的岗位会话会自动带上 `--plugin-dir`。

想在普通 shell 里直接用命令行，把 `bin/` 加进 `PATH`，或者用完整路径调用 `bin/asterism`。

## 在项目里启用

```bash
scripts/init-project.sh /path/to/project      # 或者在项目根目录运行 `asterism init`
```

它做三件事，已有的文件都不会被覆盖：

1. 把默认的 `POSITIONS.md` 放到项目根目录。
2. 建立 `.asterism/`：`config.json`（Asterism 的配置）、`claude-settings.json`（所有岗位会话共用的 Claude 配置）、各岗位的邮箱。
3. 在 `.asterism/.gitignore` 里忽略运行时状态。两个配置文件可以提交。

做完之后，`init` 会运行 `asterism doctor` 的那些检查并打印摘要：结论，以及每一项需要留意的检查。它的退出码还是它自己的，和以前一样：只有岗位表有问题时才非零。

### 检查是否就绪

```bash
asterism doctor                            # 这台机器，以及从当前目录找到的项目
asterism doctor --root /path/to/project    # 指定项目
asterism doctor --json                     # 同一份报告，给脚本用
```

`doctor` 只回答一个问题：Asterism 的预期行为能不能在这里运行？它只读。不写任何文件，不安装任何东西，不启动任何服务和会话，也不访问网络。它只运行一条命令 `claude --version`；其余的都靠在 `PATH` 里找命令或者读文件得出。其中一个文件是 Claude Code 自己的配置文件（`~/.claude.json`）：`doctor` 只读里面记录“项目的工作区是否被信任过”的那一个键，文件里的其他内容一概不报告，也从不写这个文件。

每项检查的结果是 `ready`（就绪）、`missing`（缺失）或 `warning`（警告）之一，附带观察到的值；不是就绪时还附带修复办法。每项检查要么是必需的（required），要么是可选的（optional）。

**就绪（ready）的定义：没有任何一项必需的检查是 `missing`。** `warning` 不改变结论，可选检查的 `missing` 也不改变结论。结论为就绪时 `asterism doctor` 以 0 退出，否则以 1 退出。不在项目里时只检查机器，结论里会写明。

- **环境**，必需：Linux、x86_64、Python 3.9 或更高且 `PATH` 里有 `python3`、`bash`、Claude Code 2.1.345 或更高，以及 Asterism 自己的插件文件。发行版不属于 RPM 系只是警告，没有 `git` 也只是警告。
- **可选组件**，对照项目来判断：有岗位会从当前环境开 Orca 标签页（`orca-tab` 启动器，或者在 Orca 里的 `auto`）时，Orca CLI 是必需的；有岗位用 `tmux` 启动器时，`tmux` 是必需的。`gh` 和 systemd 用户会话从来不是必需的。没有项目时这四项都是可选的。
- **项目**，必需：岗位表存在，并且 `asterism table check` 查不出问题；`.asterism/` 存在并且可写；`config.json` 和 `claude-settings.json` 有效；每个岗位都有邮箱；`.asterism/.gitignore` 忽略了运行时状态。这里不存在的东西都是 `asterism init` 会建立的：再运行一次就能补上，不会覆盖任何文件。文件存在但内容不对时要手动改，它的 `fix:` 一行会说明怎么改。项目不在 git 仓库里只是警告。
- **工作区信任**（Workspace trust），必需：Claude Code 里有能覆盖这个项目的信任记录。工作区从没被信任过时，`claude --bg` 拒绝启动会话，而脚本没法替你接受信任提示。这项检查是 `missing` 时，在项目里运行一次 `claude` 并接受提示。这项检查按 Claude Code 文档记载的规则判断：在 git 仓库里看仓库根目录的记录，所以项目在已信任仓库的子目录里也算被覆盖，而仓库之上某个目录的记录不算数；不在仓库里时，项目或它上层任何一个目录的记录都算数。
- **启动器顶替**（Launcher fallback）和**无人值守时的提示**（Unattended prompts），从不必需：岗位自己的启动器在这里启动不了会话时由什么顶上，以及岗位会话遇到本该弹出的权限提示时是拒绝还是停在那里等。你把默认行为关掉时，这两项是警告。
- **Orca 工作区**（Orca workspace），只有岗位会开 Orca 标签页时才列出：`orca-tab` 启动器把标签页开在就是项目本身或包含项目的那个 Orca 工作区里。有没有这样的工作区只有 Orca CLI 说得清，而 `doctor` 从不运行它，所以它总是一条写明“没有检查”的警告。

Orca CLI 指的是 `ORCA_CLI_COMMAND` 指向的那个命令（Orca 在它自己的终端里会设置这个变量），没有设置时是 `PATH` 里的 `orca-ide`。Asterism 从不运行裸名字 `orca`：在 Linux 上，它同时也是 GNOME 的屏幕阅读器，一运行就开始朗读。`doctor` 用同样的方式找 Orca CLI，不执行任何候选命令；找不到 `orca-ide`、或者找到的是屏幕阅读器时，它会报告出来。

就绪说的是前提条件，不代表真实会话的表现符合设计；真实会话的验证结果在 [docs/design.zh-CN.md](docs/design.zh-CN.md) 第 9 节，每一项检查列在第 12 节。

然后在项目里打开 `assistant`：

```bash
cd /path/to/project
/path/to/asterism/bin/asterism assistant start  # assistant 作为后台会话运行，这个终端接入它
claude --plugin-dir /path/to/asterism           # 或者：在这个终端里开一个普通会话
```

你在这个项目里打开的会话就是 `assistant`。把请求告诉它，它会发信给 `manager`；`manager`、`supervisor`、`lead`、`staff` 的会话由投递员按需拉起。

### 打开 assistant：之后什么都不用敲

你不需要为 `assistant` 敲 `/bg` 或 `/clear`，也不需要为了让它读信而敲任何东西。

- **`asterism assistant start`**：把 `assistant` 作为后台会话启动，或者找到正在运行的那个，或者把停掉的那个恢复，然后让你的终端接入它。你离开（`Ctrl+Z`，或者按 `←` 再退出 agent view）或者关掉终端，它都继续运行；在任何终端里再运行同一条命令就能重新打开它。这条命令一直管着这个终端：`assistant` 换到另一个会话，或者为了送信被重启，它都会自己重新接入。
- **到上下文上限时**，后台的 `assistant` 写好交接内容，由一个上下文全新的后台会话接管岗位：新会话拿到岗位说明、交接内容和未结任务，并告诉你它已接管。你的终端跟着它过去。切换的那半秒里你敲的内容不会丢：它会作为你的提示转给新会话。前一个会话在后台启动过、这时还在运行的东西不会被结束：新会话会被告知（进程号和命令），它会告诉你，你发话它才结束其中某一个。
- **用普通 `claude` 打开时**，`assistant` 照旧在你的终端里工作。到上限时 Claude Code 压缩它，hook 把上下文补回来。你让它到后台去，它就去（它自己运行 `asterism assistant background`）：在 Orca 或 tmux 里会开出一个名叫 `assistant` 的标签页或窗口，这一轮结束时一个后台副本接管岗位，你的终端原样不动。`assistant` 会告诉你开出了什么；什么都开不出来时，告诉你该运行的那一条命令。还有事没办完时你关掉它的终端，它自己接着作为后台会话运行，并且马上把事情接着办；它的进程被杀掉时，几秒之内也是这样。你要是还是敲了 `/bg`，Claude Code 接着干的那个会话会接过岗位和未结任务，旁边不会留下别的东西在运行。（还没有收到过你的消息的会话，Claude Code 会拒绝 `/bg`；`asterism assistant background` 没有这个限制。）
- **在一个项目里第一次打开时**，Claude Code 会问你是否信任这个文件夹。`asterism assistant start` 把这个提示显示在你的终端里；答案由你来给，脚本不会替你回答。每个岗位会话都要求它已经被接受：工作区从没被信任过时，`claude --bg` 不会启动。

留给你的事：打开 `assistant`、那一次信任提示，以及 `assistant` 自己的权限提示。在 Orca 和 tmux 之外的普通终端里，`assistant` 转到后台之后还要你自己运行一次 `asterism assistant start`，因为那里脚本没法开终端窗口；在 Orca 里，如果没有任何 Orca 已知的工作区包含这个项目，也是一样。

## 工作方式

- **邮箱**：每个岗位一个目录 `.asterism/mail/<岗位>/`，一封信一个 JSON 文件。`new` 未领取，`cur` 已领取，`done` 已办结。
- **投递员**：发信、回信、每个会话一轮结束时都会运行。它给每封信挑一个会话：回信优先原会话，其次是空闲会话、可恢复的会话、新建会话。暂时投不出去的信留在邮箱里等，流水账里只说一次原因。
- **送进会话**：会话忙时在两次工具调用之间交给它（PostToolBatch hook），或者等它这一轮结束（Stop hook）；空闲时由它自带的等信进程唤醒（`asyncRewake` hook，能活一天）；进程已关时用 `claude --resume` 带着信恢复，但 Claude Code 仍把它列为有进程时绝不恢复。命令运行期间信从不到达，所以会话发完信就结束这一轮；等信或轮询的命令会被拒绝，并附上这条说明。`assistant` 作为后台会话时也是这样送到的；在你自己的终端里，只有这个终端确定是它自己的，才通过 Orca 唤醒它；在普通终端里又没有等信进程时，它的信等你下一次说话。进程已经不在的后台 `assistant`，在投递的那一刻就会被发现并恢复，即使从来没有 `SessionEnd` 说过（空闲的后台会话大约一小时后会被 Claude Code 自己停掉）；这时 `asterism hr list` 和 `asterism assistant start` 会说它已停止。
- **登记册**：`.asterism/registry.json`，由 hook 自动维护；`.asterism/journal.jsonl` 是只追加的流水账。
- **退役**：上下文占用到自动压缩窗口的 80%，或发生压缩的会话，做完手上的任务后退役并关闭。不补人，下次来任务再新建。`assistant` 不退役：作为后台会话，它到上限时把岗位移交给一个新会话；在你的终端里，它被压缩。
- **任务结束**：名下没有未回复任务的会话会被关闭，对话保留。被指派驻守的岗位，或 After task 列填 `keep` 的岗位不关。从这一轮结束到真正关闭之间的两三秒里，会话的状态是 `closing`：不给它投信，也不恢复它；只有在没有东西重新启用它时，关闭才会停掉它；这期间到达的信在关闭之后立刻投递。会话的后台命令随它结束，关闭时还会结束这个会话自己的进程树里还剩下的东西。自己脱离出去的进程（比如为下一个干活的岗位用 `nohup setsid` 启动的服务器）继续运行，并在日志里记一笔。
- **任务不会无声无息地挂着**：岗位会话的一轮结束时任务还开着、又没有东西正在送给它的，会被告知一次，并拿到回复用的确切命令。它如果再次以同样的方式结束这一轮，它的上级会收到一封通知，里面有这个任务、这个会话被拒绝过的工具调用，以及它说的最后一段话。
- **打开方式**：在 Orca 里运行时开新标签页，否则开 `claude --bg` 后台会话。可以按岗位或按次指定。标签页开在就是项目本身或包含项目的那个 Orca 工作区里，会话在项目目录里启动。后台会话的 ID 由 Claude Code 自己分配，所以这种会话先在一个拉起令牌名下拉起，一旦知道真实 ID 就登记到真实 ID 名下。选定的启动器因为没有任何 Orca 已知的工作区就是或包含这个项目，或者 Orca、tmux 没装或没在运行而启动不了会话时，会话改为作为后台会话启动，并告诉你一次。
- **会话启动不了的时候**：信留在邮箱里等着，什么都不留下，既没有登记也没有文件。工作区未信任、没有任何 Orca 工作区包含这个项目、命令不存在、启动器没在运行，这些是环境条件：会告诉你一次该怎么办，不记成问题。投递员隔一段越来越长的时间再试，只要还有信在等就一直试下去；不需要任何人让它重新开始，`asterism session retry <岗位>` 只是通往下一次尝试的捷径。一次启动要等会话自己报到才算数：对一段已经不在的对话，`claude --bg --resume` 的退出码是 0，作业之后才失败。恢复不了的会话在试过几次之后被退役（一两分钟内试完），由新会话接手它的信；这些尝试不计在信的投递次数里。只有工作区未信任需要你出面：接受一次信任提示。
- **不留没人能回答的提示**：岗位会话遇到本该停下来的权限提示时，改为拒绝这次调用并继续干活，或者用信把确切需要的东西告诉上级；这会经由 `assistant` 传到你这里。它什么都不说时，由脚本代它告诉上级（见上一条）。这样做不授予任何东西，你自己打开的会话（包括 `assistant`）照常弹提示。用 `unattended_prompts` 可以改回弹提示。
- **监视器**：负责只靠时间推进的事（启动失败之后的下一次尝试、一直没确认的信、作业失败了的会话、在等人的会话）的那个进程。有这样的事时它自己启动，没有了就退出。
- **Asterism 自身的问题**：出错路径把它们记在 `.asterism/issues/` 里，只有固定的一组字段，没有自由文本。可以据此起草一份报告；只有用户能把它发出去。见下面的“报告 Asterism 自身的问题”。
- **不做的事**：不用子代理；不往任何终端里敲键；不关你打开的终端；不替你接受信任提示；不替会话批准权限；不在用户不知情时把任何东西发出本机。

## 命令

每个子命令都带 `--help`。

| 命令 | 用途 |
| --- | --- |
| `asterism init` | 初始化项目，然后打印 `doctor` 检查的摘要 |
| `asterism doctor` | 只读检查：Asterism 的预期行为能不能在这台机器、这个项目里运行 |
| `asterism table show\|check` | 查看、校验岗位表 |
| `asterism whoami` | 当前会话的岗位、上级、下级、未结任务 |
| `asterism mail send\|reply\|ack\|show\|open\|inbox` | 邮箱 |
| `asterism monitor once\|run\|start\|stop\|status` | 投递员和监视器；监视器自己启动，`stop` 之后保持关闭，直到 `start` |
| `asterism hr list\|add-position\|station\|unstation\|retire\|register\|sync` | hr 和登记册 |
| `asterism session spawn\|resume\|close\|retry` | 手动管理会话；`retry` 立刻投递这个岗位积压的信，不等投递员的下一次尝试 |
| `asterism assistant start\|status\|background\|resume-bg\|handoff` | assistant：`start` 把它作为后台会话打开并跟着它走；`background` 由 `assistant` 自己运行，把你终端里的会话转成后台会话 |
| `asterism issue list\|draft\|show\|send\|discard` | 报告 Asterism 自身的问题；`send` 只为坐在终端前的用户运行 |
| `asterism statusline` | 可选：接进状态栏，记录 Claude Code 算好的上下文占用率 |
| `asterism mcp` | 以 MCP server 方式运行 |
| `asterism hook <事件>` | hook 入口，由插件调用 |

不在会话里调用时，用 `--as <岗位>` 指定身份，例如 `asterism mail inbox --as manager`。

## 配置

`.asterism/config.json`：

| 键 | 默认 | 含义 |
| --- | --- | --- |
| `retire_pct` | 80 | 退役阈值（百分比） |
| `context_limit_tokens` | 空 | 这个百分比的分母。留空时：设了 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` 就取它；否则模型窗口不小于 1M 时取 400K；再否则取模型窗口。用 `/autocompact` 改过窗口的话要填这里 |
| `launcher` | `auto` | 默认打开方式：`auto`、`claude-bg`、`orca-tab` 或 `tmux` |
| `ack_timeout_seconds` | 300 | 已送出但没确认的信多久后重投 |
| `max_attempts` | 3 | 一封信最多投递几次 |
| `spawn_retry_seconds` | 60 | 某个岗位的会话启动失败后，投递员等多久再试；之后每连续失败一次，等待时间翻倍 |
| `spawn_max_attempts` | 5 | 连续启动失败这么多次之后，等待时间不再增长（默认配置下是 16 分钟，最长一小时），并且通知你（如果之前还没通知过）。投递员会一直试下去 |
| `launcher_fallback` | `claude-bg` | 岗位自己的启动器在这里启动不了会话时（没有任何 Orca 已知的工作区就是或包含这个项目，Orca 或 tmux 没装或没在运行）由什么启动。`none` 表示改为等那个启动器 |
| `unattended_prompts` | `deny` | 岗位会话遇到本该弹出的权限提示时怎么办：`deny` 拒绝这次调用并告诉会话接下来怎么做；`ask` 让 Claude Code 弹提示，会话一直等到有人回答 |
| `monitor_autostart` | true | 有靠时间推进的事时自动启动监视器。`asterism monitor stop` 会在这个项目里把它关掉，直到 `asterism monitor start` |
| `monitor_idle_seconds` | 60 | 自动启动的监视器连续这么久没事可做就退出 |
| `assistant_continue` | `pending` | 你终端里的 `assistant` 进程结束时（比如终端被关掉）怎么办：`pending` 表示它还有事没办完时（领了或发了还没得到回复的任务、还没读的信）接着作为后台会话运行；`never` 表示就此结束 |
| `assistant_view` | `auto` | 你终端里的 `assistant` 转成后台会话之后：`auto` 表示它位于 tmux 或 Orca 里时，在新的 tmux 窗口或 Orca 标签页里打开 `asterism assistant start`；`none` 表示什么都不开 |
| `handover_wait_seconds` | 120 | 接管 `assistant` 岗位的会话最多可以用多久启动；超过就撤回移交，岗位留在原处 |
| `mcp` | false | 拉起岗位会话时是否带上 MCP server |

`.asterism/claude-settings.json` 是所有岗位会话共用的 Claude Code 配置，拉起时通过 `--settings` 传入。默认只放行 `asterism` 命令，不改变权限模式。想统一调整权限就改这一个文件，例如加放行规则或 `permissions.defaultMode`。它不影响你自己手动打开的会话，也不会改动项目的 `.claude/settings.json`。岗位表的 Permission mode 列可以按岗位覆盖权限模式。

岗位会话实际拿到的内容比这个文件多三样，这三样都不会改动这个文件。一是环境里的 `CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF=1`，让 Claude Code 在会话被停掉时把它启动的后台命令一并结束；你在这个文件的 `env` 里给它写了值的话，保留你的值。二是 `permissions.denyInsteadOfPrompting: true`，让会话拒绝本该弹出的权限提示，而不是停在那里等：`unattended_prompts` 是 `ask` 时不加；你自己在这个文件里给这个键写了值（`true` 或 `false`）时，保留你的值并以它为准。三是给 Orca 标签页里的会话加一条放行规则 `orca-ide orchestration check`，这是 Orca 唤醒会话时让它运行的那一条命令。你选的权限模式（写在这里或岗位表里）原样传下去：模式决定什么不用问就能执行，拒绝只针对仍然要问的那些。

## 报告 Asterism 自身的问题（快速 Issue）

Asterism 自己出问题时（hook 报错、信一直没送到、会话拉不起来、`asterism` 命令崩溃），可以向 Asterism 自己的仓库提交一份报告，仓库地址取自 `.claude-plugin/plugin.json`。它不是用来报告你的项目里的问题的。

```bash
asterism issue list              # 本项目里记录下来的问题
asterism issue draft [<编号>]    # 生成报告并打印完整文本；不发送任何东西
asterism issue draft --component courier --symptom mail-not-delivered    # 报告没被记录下来的问题
asterism issue send [<编号>]     # 由你在自己的终端里运行：看完文本，输入显示的确认码，才会提交
asterism issue discard <编号>    # 丢弃一份报告
```

- **不含隐秘信息。** 报告只有固定的一组字段：组件、问题类别、异常类型、退出码、每一帧的文件、行号和函数，以及 Asterism、Python、Claude Code、操作系统和内核的版本。它不会包含异常消息、信件、任务内容、对话转录、路径、项目名、环境变量的值、主机名或用户名。没有自由文本字段。拼好的文本还会再过一遍脱敏，作为第二层。
- **由你决定。** 智能体可以记录和起草，但发不出去：`asterism issue send` 只在有人坐在交互终端前、而且不在任何智能体会话里时才运行；它先显示最终文本，等你输入它给出的四位确认码之后，才用 `gh issue create` 提交。输入别的内容就是取消。
- **没有 `gh` 时。** 命令会打印文本和新建 Issue 页面的地址，把报告粘贴进那里的“Problem report”表单即可。

公开仓库里的 Issue 任何人都能看到。设计细节，以及它能保证什么、不能保证什么，见 [docs/design.zh-CN.md](docs/design.zh-CN.md) 第 11 节。

## MCP server（可选）

`asterism mcp` 是命令行的薄包装，提供十一个工具：`mail_send`、`mail_reply`、`mail_ack`、`mail_show`、`mail_open`、`mail_inbox`、`positions`、`registry_list`、`station`、`issue_list`、`issue_draft`。它们都不会发送报告。适合没有 Bash 工具的会话和其他支持 MCP 的智能体。`mcp/asterism.mcp.json` 是配置示例；把 `config.json` 的 `mcp` 设为 `true` 后，拉起的岗位会话会自动带上它。

## 监视器

所有会话都空闲时，靠时间推进的事由监视器这个进程来做：启动失败之后的下一次尝试、把没确认的信放回队列、丢掉始终没有启动的拉起，放弃被 Claude Code 列为作业失败的会话，以及在 `claude agents` 把某个会话列为在等人时通知它的上级。只有列表写明了会话在等什么（`waitingFor`）时才发这封通知，通知只转述列表里写的内容；单是 `blocked` 这个状态不报告。

不需要任何人启动它。有会话启动或有信投递、而又有这样的事要做时，Asterism 会启动一个；每个项目只有一个，事情做完它自己退出。

```bash
asterism monitor status     # 它在不在运行，自动启动是否开着
asterism monitor stop       # 停掉它；在这个项目里保持关闭，直到 `asterism monitor start`
asterism monitor start      # 自己启动：之后它一直留到你把它停掉
```

想让它长期运行，可以用 `systemd/asterism-monitor@.service`，安装步骤写在文件开头。这是可选的。

## 测试

每个 pull request 和每次推送到 `main`，都会在 Python 3.9 到 3.15 上跑一遍测试（`.github/workflows/tests.yml`）。本地运行：

```bash
scripts/run-tests.sh            # 全部测试
scripts/run-tests.sh -v         # 逐条显示
PYTHON=python3.13 scripts/run-tests.sh    # 换一个解释器跑（测试进程、bin/asterism、替身都用它）
PYTHONPATH=lib python3 -m unittest tests.test_asterism.Lifecycle    # 只跑一组
claude plugin validate "$PWD"   # 校验插件清单（只读，不会启动会话）
```

测试里 `claude`、`orca`、`tmux`、`gh` 都是 `tests/stubs/` 下的替身。它们记录被调用的内容；`claude` 替身还记着它“启动”过的后台会话，好按实测到的 Claude Code 2.1.352 的行为作答：带 `--bg` 时忽略 `--session-id`，自己分配会话 ID，带参数恢复后台会话、或者会话还在运行时恢复它，都会另起副本；用户打开过的会话则在原地继续；被要求恢复一段它没有的对话时，退出码是 0，并把那个作业列为失败；在 `claude agents --json` 里列出自己的会话；`claude attach` 不管因为什么结束都返回 0。`orca` 替身知道哪些目录是工作区，并能说出包含某个目录的工作区，和实测到的 Orca CLI 一样。测试依赖的是文档记载而没有实测过的行为时，替身会在注释里写明。不会拉起任何真实会话，不会提交任何 Issue，也不访问网络。

## 已知限制

- 0.5.0 和 0.6.0 已于 2026-12-31 用真实会话验证过。哪些成立、哪些不成立、修复了什么，见 [docs/design.zh-CN.md](docs/design.zh-CN.md) 的 9.4。针对岗位会话和 Orca 的修复当天又用真实会话跑了一遍：一个请求在没有人碰任何东西的情况下大约一分钟走完五个岗位（此前是 11 分钟），被拒绝的会话无论模型配合与否都把它需要的东西送到了上级那里，对话已经不在的会话 43 秒后被放弃、由新会话接走了它的信，位于 Orca 工作区子目录里的项目也开出了标签页。
- 没有在真实会话里见到、只用替身测试过的：auto 模式分类器的拒绝（`PermissionDenied` hook）；拒绝等信的命令、在两次工具调用之间交信，因为那次运行里没有会话试图等待；在没有插件 hook 的情况下运行而被停掉的会话；关闭亲自结束某个进程，因为真实运行里属于会话自己的东西都已被停止本身结束（测试里结束的是真实进程）；Orca 没在运行；`tmux` 启动器，它从 0.3.0 之后就没有用真实会话跑过。
- `assistant` 不再需要 `/bg` 和 `/clear`。对 0.5.0 和 0.6.0 的验证在 `assistant` 自身这一侧发现的问题（9.4 的 A1 到 A6）已经修复，修复已于 2026-12-31 用真实会话跑过（见 9.5）：还有事没办完时终端被关掉的 `assistant`，两秒后已在后台接着办事，并在第一轮里处理了等着它的信；进程被杀掉的那一种，两秒后就被发现，不需要有信来；回合结束时记下的占用和转录一致；进程已经不在的后台 `assistant` 被列为已停止，下一封信在原 ID 下把它恢复；`/bg` 和到上限的移交都成立，接管的会话把前任留下还在运行的东西告诉了用户。仍未用真实会话核实的有：移交失败时的通知、比 `/bg` 起的会话更快的“继续”（替身测试让两者以每一种先后相遇）、等信进程活满一天、通过 `asterism assistant start` 接受信任提示、执行移交的进程中途死掉，以及开不出标签页时 `asterism assistant background` 说什么。在普通终端里、等信进程又不在了的 `assistant`，它的信要等你下一次说话；失败的“继续”不会自己再试，它的通知里写着该用的命令。
- 没人接入的后台 `assistant` 遇到权限提示时会一直等到你打开它：它照常弹提示。
- `asterism issue send` 只对着 `gh` 的替身运行过。开发期间没有提交过真实的 Issue，issue 表单也没有被 GitHub 渲染过。
- 只支持 Claude Code 作为会话运行时。
- 从插件市场安装只在隔离的配置里试过，还没有在真实会话里试过。岗位会话总会同时带上 `--plugin-dir`；按 Claude Code 文档的说法，`--plugin-dir` 指定的插件会在该会话里替换同名的已安装插件，所以插件不会被加载两次。这一点还没有在真实会话里观察过。
- 命令行入口放在 `bin/` 目录。Claude Code 接受带 `bin/` 的插件，claude.ai 不接受。目前不打算发布到 claude.ai，所以没有调整结构；要发布到那里的话，需要把入口移到别的目录并按路径调用。

## Star 历史

`Record star history` 工作流（`.github/workflows/record-star-history.yml`）每天重新生成这张图，提交到 `stats` 分支。

![wheakerd/asterism 的 Star 历史](https://raw.githubusercontent.com/wheakerd/asterism/stats/stars.svg)

## 许可证

本项目按 Apache License 2.0 授权，全文见 `LICENSE`。
