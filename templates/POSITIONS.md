# Position table

This table is the single source of positions for the Asterism position-based workflow. It lives in the project root.
Every added position goes into this table: run `asterism hr add-position <name> --parent <superior> --duty <duties>`,
or add a row by hand and then run `asterism table check`.

| Position | Kind | Reports to | Duties | Max sessions | After task | Reuse | Launcher | Permission mode | Model |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| assistant | built-in | user | The session the user has open. Passes the user's requests to the manager, tidied up or as they are, and relays the manager's replies to the user | - | keep | resume | current | - | - |
| hr | system | assistant | Keeps the registry: registers sessions, marks retirement, stations positions, adds positions. Run by scripts; uses no model session | 0 | - | - | script | - | - |
| manager | built-in | assistant | Understands the requests the assistant passes on, splits them by feature and assigns them to the supervisors whose duties match; combines the supervisors' replies and replies to the assistant | 1 | close | resume | auto | - | - |
| supervisor | built-in | manager | After taking a task, splits it the way feature branches are split and gives each feature to the matching lead; combines the results and replies to the manager | 2 | close | resume | auto | - | - |
| lead | built-in | supervisor | Owns one feature. Splits it across several staff sessions when it can move in parallel, otherwise assigns one; checks the result and replies to the supervisor | 3 | close | resume | auto | - | - |
| staff | built-in | lead | Implements one feature task and replies to the lead when it is done | 6 | close | new | auto | - | - |

## What the columns mean

- **Kind**: `built-in`, `added`, or `system` (run by scripts, with no model session).
- **Reports to**: the superior position. Only direct superiors and subordinates can write to each other. `user` means the position faces the user directly.
- **Max sessions**: how many sessions of this position may run at the same time. `-` means no limit.
- **After task**: `close` (the process is closed when the task ends; the conversation remains and can be brought back) or `keep`. A stationed position is always kept.
- **Reuse**: `resume` (a new task first resumes a session of this position that is not retired) or `new` (every new task gets a new session).
- **Launcher**: `auto` (a new tab inside Orca, otherwise a background session), `claude-bg`, `orca-tab` or `tmux`. `current` and `script` are for the assistant and hr.
- **Permission mode**: `-` leaves it unspecified, so the default applies. A value is passed to the session as `--permission-mode`.
- **Model**: `-` uses the default model.

Do not rename the header columns. A session that reaches the context usage threshold, or that is compacted, retires
once the tasks it holds are finished. Nobody replaces it at that moment; a new session is created when the position
gets its next task.
