# Agent Dispatch 进阶参考

## 分析分工示例

用户只问「这个需求值得做吗？」时，先从已有线索确定对象。假设项目文档提议为大文件上传增加断点续传，客服记录里有不少「上传失败」。可以同时查失败集中在哪个阶段、现有上传接口能否保留已传分片。若大多数失败发生在上传前的格式校验，优先改进格式提示。若大文件常在传输中断线，再评估续传能节省多少重传时间。

若同时找到「断点续传」和「批量下载」两份需求，且没有线索能区分，就问「你想评估断点续传还是批量下载？」若已确定是断点续传，只缺失败阶段的统计，就先给出上述条件判断，并说明查哪类日志能验证。

从用户要做的决定倒推分工。下表的每一行给出一种拆法，按材料选取能独立回答的问题。

| 场景 | 可同时调查的问题 | 主会话核对重点 |
| --- | --- | --- |
| 需求分析 | 谁在什么场景遇到困难？现有流程哪里还满足不了需求？ | 用实际案例核实需求边界和验收条件 |
| 方案设计 | 哪些路径能达成目标？哪些约束或失败情形会排除某些路径？ | 拿同一组关键场景检验候选方案 |
| 产品规划 | 哪些用户问题最值得先解决？现有能力和资源能支撑哪些改动？ | 说明优先级、依赖和本期暂缓项 |
| 架构设计 | 数据如何流动、边界在哪里？故障、兼容和迁移有哪些限制？ | 对照现状检查接口、故障影响和迁移顺序 |
| 决策评估 | 各选项在相同条件下收益和成本如何？什么证据会改变选择？ | 区分已证实的差异和基于假设的推断 |

例如「小说创作系统下一版该做什么？」可以同时查作者反馈中的高频痛点、现有功能覆盖和实现依赖。若反馈集中在长篇前后矛盾，而项目已有角色卡，先核实问题出在信息缺失还是写作时难以查阅，再决定补数据还是改交互。没有反馈材料时，明确标注假设，避免把推测当成用户事实。

## 并行派发与集成

- **只读分析。** 子会话基于同一版本独立回答，禁止改文件或再派发。指定一份报告时由一个写入者汇总。分析结果不能代替实施后的独立复核。
- **CLI 限制。** `--kind research` 只调整提示，`work` 仍可写入。只对有明确验收标准的内容用 `review`，它要求验收 JSON。没有合适的只读执行者时，主会话自行分析。同一 Git 工作区的原地 CLI 轮次共用排他锁，包括 `review` 和 `verify --readonly`，需串行执行。
- **跨会话协作。** 各主会话用独立标识和同一 `AGENT_DISPATCH_HOME`。原地任务从立项到 `finish` 占用整个 Git 工作区或非 Git 目录，重叠的父子目录也受保护。其他主会话仍可立项、排计划和查看看板。若 `init` 返回 `workspace_pending=true`，先查看 `warnings`，改用独立工作树或等占用方结案。等待后的首次轮次会核对初始快照，现场已变化或无法核实时重新立项。原生直接编辑、外部程序及使用不同状态目录的进程需自行错开写入。
- **Git 并行写入。** 主会话为每项工作分别执行 `init --worktree`，使用同一主会话标识、核对过的基准提交、不同的任务 ID 和互不重叠的 `--scope`。把共享约定与各自验收标准写入任务说明。通过宿主并发启动各 ID 的 `work` 并分别跟踪结果。同一 ID 的工作、验证、复核和返工始终串行。
- **依赖与隔离。** 新工作树看不到源仓未提交的改动，也看不到其他工作树的产物。只依赖接口约定时可传递约定并行开发。必须读取前序改动时，等它集成后在包含改动的工作区继续。必须原地写的任务与其他写入错开，保留能并行的只读分析。还要避免争用数据库、端口或生成目录。不得为并行擅自提交或切分支。
- **回灌与验证。** 逐项检查实际差异、范围、验证与复核证据。向同一源仓回灌时串行处理，每次按源仓最新状态先执行 `apply --dry-run` 再决定是否 `apply`。遇到路径重叠先核对归属和改动，保留现场。集成后运行跨模块检查，集成改动影响原复核结论时重新复核。

例如，用户只说「给订单页增加批量导出」。先约定请求参数和响应格式，再让两个 Worker 分别完成服务端导出与测试、页面交互与测试。共享类型由一方维护。依赖两端实际实现的端到端测试等集成后再跑。

## 分组与补位

主会话维护一份清单，逐项记录交付物、负责人、写入范围、依赖和验收结果。能独立验收的两个小功能分别带上自己的测试。只有一个修复目标时，即使涉及多个文件也可以一起做。

例如要写 30 篇手册，先按主题、共用资料和篇幅估算工作量。两篇复杂的迁移指南各自一组，其余 28 篇可按主题分成四组，每组 7 篇。逐项核对 30 篇都有唯一归属。数量仅供示例，资料差异大时继续细分，短小且共用上下文的任务可以合并。

1. 分别核实原生会话名额、CLI 并发限制和共享资源。假设能同时运行三组，先启动两篇迁移指南和一组已就绪的手册。优先做后续工作依赖的部分。
2. 每释放一个名额，立即从已就绪的工作中补上一组。遇到阻塞，继续推进无依赖的组。验证和复核也要计入相应资源的占用。
3. 若某主题明显更耗时，调整尚未派发的分组。限流时减少并发。重试前核实在途任务及已有成果，避免重复写入。最后统一检查术语、遗漏、重复与链接。

## 非 Git 文档并行交付

适用于在同一个已有的非 Git 目录里**批量新增文件**。先约定文件名、受众、术语和验收条件。每组使用各自的私有空目录，和目标目录、状态目录相互独立，均在 Git 仓库外。需要本机有 Git 来检查目录边界，无需建仓。把获准使用的事实和材料摘要直接写入各组的 `--spec` 或 `--spec-file`，执行者只在组内工作。`--git-isolated` 限制继承环境的 Git 行为，不提供文件系统沙箱。

以下示例沿用主流程的 `dispatch` 函数和同一主会话标识。将 `out` 换成用户指定的已有目录，先用 `doctor` 核对环境与权限。

```sh
out=/path/to/manuals
dispatch doctor --cwd "$out"
first=$(mktemp -d "${TMPDIR:-/tmp}/docs-a-XXXXXXXX")
second=$(mktemp -d "${TMPDIR:-/tmp}/docs-b-XXXXXXXX")
a=${first##*/}
b=${second##*/}
common='面向客服，每篇含操作步骤和完成标志。只根据给定事实撰写，不读目录外文件。'
dispatch init --cwd "$first" --task-id "$a" --kind docs --git-isolated \
  --title '订单查询' --scope 'search.md,filter.md' \
  --spec "$common 在订单页输入订单号点查询显示匹配记录。选择状态点筛选显示该状态的订单。每项各写一篇。"
dispatch init --cwd "$second" --task-id "$b" --kind docs --git-isolated \
  --title '导出订单' --scope 'export.md' \
  --spec "$common 在订单页点导出，选择 CSV 后点下载，浏览器保存 orders.csv。"
```

两次立项都成功后，在宿主中并发启动 `dispatch work "$a"` 和 `dispatch work "$b"`。每组完成就独立核对结果，依次运行下列检查。任一步失败先处理该组，其他组继续。

```sh
dispatch verify "$a" --readonly --cmd 'test -s search.md && test -s filter.md'
dispatch review "$a"
dispatch report "$a" --refresh

dispatch verify "$b" --readonly --cmd 'test -s export.md'
dispatch review "$b"
dispatch report "$b" --refresh
```

主会话核对正文和跨组一致性，再预演整批交付。检查目标、文件名、来源任务和每份文件的 SHA-256 后，用预演返回的 `manifest_sha256` 交付同一批文件。

```sh
dispatch collect "$a" "$b" --dest "$out" --dry-run
digest='替换为核对过的 manifest_sha256'
dispatch collect "$a" "$b" --dest "$out" --expect "$digest"
```

- 每组的 `--scope` 必须逐个列出普通文件名。目录中不得有额外内容、子目录、隐藏文件、敏感文件名、通配符、软链接或多重硬链接。组间重名、目标已有同名条目、预演后目标目录身份或清单变化时拒绝写入。
- 预演不写目标目录。两次检查均要求完整审计和当前有效的 `PASS` 复核。凡运行过验证，最后一轮实施后须重新验证通过，零项测试或输出不全需重验。先补验未决的 `UNVERIFIED` 项，已有终审记录须仍有效且为 `accepted`。
- 交付使用同一文件系统上的硬链接逐份原子新增，整批可能部分完成。若中途失败，核对 `delivered` 和目标现场，保留冲突文件与草稿，单独处理剩余项。核对交付后逐组 `finish`，再清理本次创建且不再需要的草稿目录。
- 修改既有文件、需要子目录或环境无法隔离时，可让只读子会话分别返回完整草稿，再由一个写入者核对现有内容、统一落盘并验证。

## 原生与混合派发

### 选择执行者

以宿主提供的产品身份和实际可用工具为准。Claude Code 对应 `claude`，Codex 对应 `codex`，Antigravity 对应 `agy`，Pi 对应 `pi`，OpenCode 对应 `opencode`。模型名和本机安装的 CLI 都不能证明宿主身份。目标优先取本轮显式指定的 Agent，返工沿用最近实际 Worker，其他情况取任务对应角色的默认值。

未指定执行者且无需 CLI 留证的纯只读并行分析，优先使用当前宿主的原生子会话。实现任务默认由 Claude Code 执行、OpenCode 复核。在 Claude Code 中可用原生 Worker，再用 OpenCode CLI 复核。在 Codex 中，默认配置会分别调用 Claude Code 和 OpenCode CLI。指定 Reviewer 为 `codex` 后，若宿主能限制只读，可由 Codex 子会话复核。

主会话确认宿主允许派发、能访问指定目录，并能满足权限策略。需要逐轮文件范围审计、只读快照记录、脚本持久化全部轮次、并行写入、`apply` 或 `collect` 时，从立项起全程使用 CLI。Git 并行写入各用独立工作树，非 Git 新文档各组使用私有草稿目录。

### 原生派发与复核

1. 主会话在写入前记录工作区原有改动，给子会话传递原始需求、执行目录、范围、验收标准和本轮指令。明确禁止递归调用本技能、再派发或执行 Git 写操作。Worker 须保护已有改动，返回变更清单、理由、检查结果和遗留问题。
2. 主会话核对实际差异，按验收标准执行验证，记录命令、退出码和相关输出。全原生时直接运行，混合时通过 `dispatch verify` 运行。变更后重新核对证据时效。
3. 用独立于 Worker 的只读子会话复核。提供原始需求、范围、脱敏后的实际差异、变更清单和验证证据，要求逐项检查当前文件，将日志和自述仅作证据。主会话比对复核前后工作区，按[复核格式](../resources/review-schema.json)核对返回值。出现意外修改、验收证据缺失或结论与检查项矛盾时，先排查再采信。

### 混合交接与续接

- 任一环节预计用脚本时，首次写入前在同一目录 `dispatch init`。原生轮次不持有脚本锁，等上一轮结束后再执行下一轮。若写入后才发现需要 CLI，补做 `init` 无法覆盖此前改动，须另行提供原始差异并说明覆盖范围。
- 原生 Worker 转 CLI Reviewer 时，先核对 `dispatch diff` 和验证结果。用 `dispatch review "$id" --focus '最新实现来自原生 Worker，脚本内旧 Worker 记录已过时。以当前差异和最新验证为准。变更摘要：…'` 传递简短脱敏摘要。CLI Worker 转原生 Reviewer 时，按上节交接 `dispatch diff`、`status --refresh` 和验证命令的实际输出。
- 主会话分角色记录最近实际执行者、执行方式、会话和结果。只续接同任务、同目录、同角色且执行方式和 Agent 匹配的最近有效会话。原生续接用宿主工具。切换或无法确认时新开会话并补齐上下文。转回 CLI 返工用 `rework --agent AGENT --fresh`，转回 CLI 复核用 `review --agent AGENT`，省略 `--resume`。
- 终审分别汇报原生和脚本轮次。`status` / `report` 可能保留较早的 CLI 结论，原生复核结果由主会话单独核对和报告。

## 命令与参数

以下 `dispatch` 为 [主流程](../SKILL.md) 中调用 `scripts/dispatch.py` 的函数。`ID` 为 `init` 返回的 `task_id`；`FILE` 可用 `-` 从标准输入读取。方括号内为可选项，圆括号中二选一。

```text
dispatch doctor [--cwd DIR]
dispatch init [--cwd DIR] --title TEXT (--spec TEXT | --spec-file FILE)
              [--kind general|code|docs|research] [--scope GLOBS] [--task-id ID] [--session SID]
              [--worker AGENT] [--reviewer AGENT] [--worktree [--base-ref REF] | --git-isolated]
dispatch plan ID [--done STEP] [--doing STEP] [--next STEP] [--session SID]
dispatch work ID [--agent AGENT] [--model M] [--effort E] [--permission-mode P]
                 [--extra TEXT | --extra-file FILE] [--timeout SEC] [--session SID]
dispatch verify ID --cmd CMD [--cmd CMD ...] [--readonly] [--timeout SEC] [--session SID]
dispatch review ID [--agent AGENT] [--model M] [--effort E] [--focus TEXT] [--resume] [--timeout SEC] [--session SID]
dispatch rework ID (--feedback TEXT | --feedback-file FILE) [--agent AGENT] [--fresh]
                   [--model M] [--effort E] [--permission-mode P] [--timeout SEC] [--session SID]
dispatch list [--active-worktrees] [--current-session | --session SID] [--include-finished]
dispatch board [--current-session | --session SID | --all | --terminal TTY PID] [--include-finished]
               [--details [--watch] | --watch | --json [--log TASK_ID]]
dispatch native ID --status {running,completed,failed,cancelled} [--title TEXT] [--agent NAME] [--cwd DIR] [--session SID]
dispatch bind [--session SID] [--terminal TTY PID]
dispatch panel-hook
dispatch logs ID [--round N] [--tail N] [--raw]
dispatch stats [--days N] [--cwd DIR] [--text] [--current-session | --session SID]
dispatch attach ID [--session SID]
dispatch finalize ID --decision {accepted,changes_requested,blocked} --evidence TEXT [--evidence TEXT ...]
                     [--resolve N [--resolve N ...]] [--session SID]
dispatch note ID --source {human,main_session} --result {confirmed,failed,inconclusive,retracted}
                 [--subject CHECK] [--round N] [--observed-at TIME] [--summary TEXT] [--evidence TEXT ...]
                 [--ref KEY=VALUE ...] [--supersedes NOTE_ID] [--idempotency-key KEY] [--from-json -] [--session SID]
dispatch finish (ID [ID ...] | --stale [--older-than-days N]) [--dry-run] [--session SID]
dispatch resume ID
dispatch status ID [--refresh]
dispatch report ID [--refresh]
dispatch diff ID [--stat]
dispatch apply ID [--dry-run | --expect SHA256] [--session SID] [--allow-out-of-scope]
                  [--allow-incomplete-audit] [--allow-readonly-edits]
dispatch collect ID [ID ...] --dest DIR (--dry-run | --expect SHA256) [--session SID]
dispatch cleanup [ID] [--applied [--all-sessions]] [--dry-run | [--force] [--purge]] [--session SID]
dispatch reconcile ID [--terminate-child] [--confirm-stopped] [--session SID]
dispatch prune [--older-than-days N] [--dry-run] [--all-sessions] [--include-unassigned] [--session SID]
```

`doctor` 检查 CLI、模型、当前主会话标识、项目权限、状态目录是否与工作区重叠、复核 Schema 和存储积压。`init` 默认使用当前目录；`--worktree` 仅适用于 Git，基准 `--base-ref` 默认 `HEAD`，以 detached HEAD 检出，不创建任务分支。自定义 ID 须唯一，以字母或数字开头，限 64 个 ASCII 字母、数字、点、下划线或连字符，不含 `..`。

## 轮次与权限

| AGENT | Worker | Reviewer |
| --- | --- | --- |
| `claude` | 默认读取项目与用户配置；缺失或为 `default`、`manual`、`plan` 时用 `acceptEdits` | `plan`，加 `--safe-mode` 和 `--tools Read,Glob,Grep`，并禁用常见编辑工具；CLI 尽力限制为只读，不是操作系统沙箱 |
| `codex` | `--no-daemon`，`workspace-write`，不请求审批 | `--no-daemon`，`read-only`，不请求审批 |
| `agy` | `--no-server`，默认 `auto` | `--no-server`，`plan` 并启用 CLI 沙箱 |
| `pi` | 沿用 Pi 的工具和信任配置 | 仅开放 `read,grep,find,ls`，禁用扩展、MCP 和受信任设置控制的项目资源 |
| `opencode`（OpenCode v2） | 沿用配置，交互审批请求自动拒绝 | 通过独立的 `agent-dispatch-review` 角色仅开放 `read,glob,grep` |

- `--permission-mode` 只适用于 Claude（`acceptEdits`、`auto`、`manual`、`dontAsk`、`plan`、`bypassPermissions`）及 agy（`accept-edits`、`auto`、`plan`）。Claude 的 `bypassPermissions` 跳过权限检查，只能在可信隔离环境使用。检查 `permission_denials`，不要为跑测试直接放宽权限。
- 主会话派发时不传 `--model` 或 `--effort`，模型和推理强度均由工具按自身配置和默认行为决定。以下取值仅供手动调用 CLI 时参考：Claude、agy 和 Pi 支持 `low`、`medium`、`high`、`xhigh`、`max`，agy 还支持 `none`，Pi 还支持 `off`、`minimal`（映射到 `--thinking`）。Codex 以所选模型支持的值为准。
- Pi 使用 `--print --mode json`。会话按任务保存在 `pi-worker/` 和 `pi-reviewer/`，返工和复审按对应会话 ID 续接。Pi 即使请求失败也可能返回退出码 `0`，需检查 `status` 和 `warnings`。调度器要求收到正常的 `agent_settled` 和 `stopReason=stop` 的最终助手文本，审核结果还要通过 JSON 校验。
- OpenCode v2 使用 `run --standalone --format json --archived`。会话保存在 OpenCode 本机数据库中，续接前通过 `session.get` 核对 ID、工作目录和包含任务 ID 与角色的标题。会话丢失或不匹配时新开会话。复核权限通过子进程的 `OPENCODE_CONFIG_CONTENT` 设置。只取最后一步 `reason=stop` 的助手文本，复核 JSON 由调度器校验。
- OpenCode 可用 `--model provider/model#variant`，或用 `--model provider/model --effort high`。显式 `--effort` 覆盖模型名中的变体，取值由模型提供方决定。只传 `--effort` 时需能识别模型，可用 `doctor` 检查默认配置。OpenCode 事件流省略模型名，`models_used` 依据指定模型或检测到的配置记录。
- `work` 新开会话，`--extra` / `--extra-file` 只补充本轮提示。`rework` 默认沿用最近 Worker 的 Agent，同 Agent 时默认沿用权限策略。`--fresh` 重开会话，不重置工作区。例：`dispatch rework "$id" --agent claude --fresh --feedback '仅修复解析器，保留测试'`。
- 续接仅检查相应角色的最近一轮，不向前找旧成功轮次。任务、目录、Agent 须匹配，上一轮须完成且有会话 ID；`review --resume` 还要求只读策略相同、Schema 合法、审计完整且无意外改动。无法续接时检查 `*_resume_fallback` 和 `resumed_from_round`。
- `work` / `rework` 默认超时 900 秒，`review` 600 秒。`verify` 依次用 `/bin/sh -c` 执行各条 `--cmd`，每条默认 300 秒，外层等待时间要覆盖整轮。只执行审核过的命令。
- Reviewer 会收到最近一轮验证中每条命令的退出码和脱敏输出，标准输出与标准错误各取末尾最多 2000 个字符（失败命令放宽至 4000 个字符）。`verify` 在输出预览中识别到 `Ran 0 tests` 等常见提示时记录 `zero_tests`，保留原退出码。
- Review diff 总长超过 60,000 字符时，优先保留范围内业务文件、后置 lockfile 和生成文件，按文件公平分配预算并在提示词末尾列出被截断或省略的文件路径。`review --resume` 保留全量证据，同时补充自上一轮复核以来的变更文件清单。
- 复核摘要、验收清单或单项证据为空时记录 `review_evidence_missing`。核对 `verdict_inconsistency` 指出的矛盾及 `verdict_advisory` 提示的未验证项。告警保留 Reviewer 的原始结论。

### 超时与重试

Agent 返回失败或超时时，查看该轮 `diagnosis.kind` 和 `diagnosis.advice`。诊断依据有限的日志片段，原始退出码与 `error_kind` 仍保留。先检查 `dispatch diff ID` 与工作区，确认已有操作的结果，再由主会话选择下一步。

- `upstream_429`、`upstream_5xx` 提示上游限流或服务异常。退避并降低并发，持续失败时按用户指定的执行者范围改用 `--agent`。
- `timeout_progress` 表示日志里有执行进展。拆小任务、缩小复核范围，或根据实际耗时调整 `--timeout`。
- `timeout_no_progress` 表示采样内缺少可见进展。核对进程、权限与日志后再新开会话。协议或进程失败时先检查终态事件、工具配置和错误输出。
- 失败轮次无法续接。确认写入现场后用 `rework ID --fresh --feedback '剩余工作'`，复核用 `review ID --focus '本次重点'`。避免自动重放有副作用的操作。

## Git 压测隔离

用 `mktemp -d` 在项目外准备当前用户独占的目录，以下示例用 `$fixture` 指代它。将已审查的测试程序放在该目录内，所有临时仓库和裸远端放在其子目录中。

```sh
dispatch init --git-isolated --cwd "$fixture" --kind research --title '本地 Git 压测' \
  --spec '在当前目录运行 python3 -B stress.py，仅使用目录内的本地测试仓库，报告退出码和断言。'
```

显式传入 `--cwd`，避开 Git 仓库、裸仓库及其子目录。`--git-isolated` 与 `--worktree` 互斥。执行前检查目录身份与私有权限，目录被替换时拒绝执行。Worker、Reviewer 与验证命令继承 `GIT_ALLOW_PROTOCOL=file`，禁用 Git 全局和系统配置、交互式凭据提示与向夹具外的仓库自动发现。测试脚本需自行设置本地测试身份。

这些限制作用于继承环境的 Git 进程。显式访问其他本地路径、覆盖环境或使用其他网络客户端超出保护范围。需要强隔离时使用操作系统沙箱。`--scope` 只审计文件，Git 远端和引用变化要在测试中另行断言。

## 范围与观察盲区

`--scope` 相对 `init --cwd`，多个模式用逗号分隔并整体加引号。省略表示不限制；拒绝空范围、绝对路径、`..` 路径段和非法字符类。Git 子目录任务可用 `--scope .` 限定该子树。

| 模式 | 匹配范围 |
| --- | --- |
| `README.md,src/` | 顶层 README 和 src 子树 |
| `*.md` / `./*.md` | 任意层文件名 / 仅顶层 |
| `src/*.py` / `src/**/*.py` | src 直接子文件 / 含嵌套目录 |
| `docs/*/` | docs 下每个一级子目录中的所有文件 |

Git 观察已跟踪文件和未忽略的未跟踪文件。忽略规则不会隐藏已跟踪文件。快照记录暂存变更的模式和对象 ID，即使工作区文件内容相同，也能识别暂存、撤销暂存和替换暂存内容。检查 `observation.touched_files`、`out_of_scope_files`、`audit_complete`，特别留意原有脏文件和 `HEAD` 变化。

在普通目录下发现直接子仓时，新任务使用 v3 快照。每个仓库按 Git 规则采集，沿索引记录的子模块逐层检查，最多探测 32 个仓库。即使父仓忽略子模块的改动，子模块里的改动仍按父目录相对路径列出，例如 `app/vendor/lib/main.py`。仓库新增、移除、替换，或子模块缺失、损坏时，审计会标为不完整。可用 `status ID --refresh` 查看现场告警。旧任务沿用立项时的策略，单仓库和 `--git-isolated` 任务继续使用 v2。

仓库外的普通文件只提供变化清单和当前内容预览。v3 最多盘点 2,000 个普通文件，单文件哈希上限 10 MiB，合计 100 MiB。超出哈希预算后仍会盘点文件，`coverage=full` 和 `hash_skipped=true` 可以同时出现，此时终审仍缺少完整指纹。

Reviewer 的 CLI 尽力限制写入，`verify --readonly` 事后检查改动。两者通过前后快照记录 `observation.unexpected_edits`，发现意外修改会阻止回灌。写后还原或观察范围外的修改可能漏报，快照检查不能替代操作系统沙箱。

## 主会话归组

- 主会话标识依次取 `--session SID`、`AGENT_DISPATCH_SESSION_ID`、`CODEX_THREAD_ID`、`CODEX_SESSION_ID`、`OPENCODE_SESSION_ID`、`ANTIGRAVITY_ROOT_CONVERSATION_ID`、`ANTIGRAVITY_CONVERSATION_ID`。标识以 ASCII 字母或数字开头，限 128 个 ASCII 字母、数字、点、下划线、冒号或连字符。用独立的非敏感标识，同一主会话跨项目复用；Worker 和 Reviewer 的续接 ID 各自独立。
- `init` 将标识存为 `main_session_id`，可从立项结果或 `status ID` 获取。没有标识的任务归入全局列表。旧任务由 `attach ID` 显式接手，转入目标会话并恢复编排。只读的 `resume ID`、`status ID` 和 `board` 不会变更归属。
- 轮次、终审、交付、清理和恢复都校验任务归属。`apply --dry-run` 与 `cleanup --dry-run` 可跨会话预览，`collect` 预演要求每个草稿任务都属于当前会话。无标识的独立终端只能直接操作无归属任务。显式 `--session` 优先于环境变量，仅填写自己的主会话标识，接手用 `attach`。
- 已识别主会话时，`board` 默认只看该会话正在编排的任务。独立终端没有会话标识时默认显示全局，使用 `board --session SID --watch` 每 2 秒查看指定会话，`--details` 显示完整 ID 和路径。`board --all` 与无会话筛选的 `list` 显示全部记录。`--current-session` 缺少标识时直接报错，避免误报其他会话的任务。
- `finish ID` 只结束本会话对该任务的编排，保留历史和审计记录。会话查询加 `--include-finished` 可查看已结束任务。再次启动新轮次后自动恢复在所属会话中显示。任务锁忙或有未结束的 `running` 轮次时，`attach` 和 `finish` 都会拒绝操作。

### Ghostty 面板与原生任务

- `dispatch plan ID --done '查需求' --doing '写实现' --next '验证' --next '交付'` 替换所属会话中未结案任务的完整计划。按完成、进行中、待办分组，每组可省略或重复参数，至少提供一步，每步标题均须非空。`finish` 前更新最后一次进度。
- `dispatch bind --session SID` 把主会话关联到当前终端；也可用 `--terminal TTY PID` 指定设备和前台进程。映射只影响面板展示，不会接手任务。同一终端进程切换会话时重新关联。
- `dispatch board --json --terminal TTY PID --include-finished` 查询该分屏，未关联或查询中映射失效时返回空看板。`--terminal`、`--log TASK_ID` 均要求 `--json`；后者为可见且有轮次的脚本任务附上最近一轮的日志预览。`--json` 只输出一次，不能与 `--details`、`--watch` 同用。
- 宿主可将[面板 Hook 事件](../README.md#同一个终端进程切换会话与原生子任务)以 JSON 从标准输入传给 `dispatch panel-hook`。`SessionStart` / `UserPromptSubmit` 尝试关联终端；`SubagentStart` / `SubagentStop` 按 `agent_id` 登记运行和结束。事件须含父会话 `session_id`，显式 `AGENT_DISPATCH_SESSION_ID` 优先。子层事件不登记。
- 未配 Hook 时，主会话可在原生子会话启动后手动登记。首次必须用 `running` 和非空标题，`--cwd` 指定已有项目目录（默认当前目录），后续更新不改变目录。结束时用相同 ID 和 SID 记录 `completed`、`failed` 或 `cancelled`。记录仅供 JSON 看板和面板显示，结论以宿主记录为准。

```sh
dispatch native agent-123 --session demo --status running --title '核对导出结果' --agent Codex --cwd "$PWD"
dispatch native agent-123 --session demo --status completed
dispatch board --json --session demo --include-finished
```

## 终审与补证

在验收现场仍可用时运行 `report ID --refresh` 并核对复核证据。若第 2 和第 5 个 `dod_checks` 标记为 `UNVERIFIED`，主会话实测通过后可记录：

```sh
dispatch finalize "$id" --decision accepted --resolve 2 --resolve 5 \
  --evidence '第 2 项在窄窗口实测通过' --evidence '第 5 项拖放排序后重载结果一致'
```

`--resolve` 使用复核清单从 1 开始的原始序号。`--evidence` 至少提供一条非空、脱敏的实际证据。`accepted`、`changes_requested`、`blocked` 分别表示主会话接受、要求修改、遇到阻塞。已有归属的任务由所属主会话记录。终审按轮次和工作区指纹留存，`status` 和 `report` 的 `--refresh` 用于复查时效。原始复核结论和告警保留，终审后仍需单独执行 `finish`。

## 业务核验

主会话根据实测证据用 `--source main_session` 记录，用户亲自核验用 `human`。每条记录只描述一个检查项。同一轮里，学员端与 H5、业务拦截、埋点响应和服务端落库各用独立的 `--subject`。例如，拿到 HTTP 200 可以确认客户端收到了成功响应，确认落库还需要服务端日志或查库结果。

```sh
dispatch note "$id" --source main_session --round 1 --subject h5.business.block --result confirmed \
  --summary 'H5 触发业务拦截' --evidence '业务接口返回 HTTP 403'
dispatch note "$id" --source main_session --round 1 --subject h5.telemetry.response --result confirmed \
  --observed-at 2026-12-31T10:10:00+08:00 --from-json - <<'EOF'
{"summary":"收到埋点回执","evidence":["埋点接口返回 HTTP 200"],"refs":["http=200"],"idempotency_key":"h5-response-r1"}
EOF
dispatch note "$id" --source main_session --round 1 --subject h5.telemetry.storage --result inconclusive \
  --summary '落库待查' --evidence '当前只有客户端回执'
```

- `confirmed` 表示符合预期，`failed` 表示实测异常，`inconclusive` 表示证据不足。更正时传 `--supersedes n1` 并给出新的结果、摘要和证据。撤回时传 `--supersedes n1 --result retracted`，摘要填写撤回原因。两者继承原轮次和检查项，只追加历史。前 50 条可正常录入，之后仅可更正或撤回，总计最多 64 条。
- 检查项为 1 至 64 个字母、数字、下划线、点、斜杠或连字符，以字母、数字或下划线开头。摘要限单行 200 字，证据 1 至 8 条，每条限单行 400 字，标签最多 8 条。检查项、摘要、证据和标签按原文保存。用 `--from-json -` 经标准输入传入最多 32 KiB 的 UTF-8 对象，可含 `subject`、`summary`、`evidence`、`refs` 和 `idempotency_key`，每个字段只提供一次。
- `--round` 默认最新轮次，立项后尚未执行时为 0。`--observed-at` 使用带时区的 ISO 时间，首次省略时取录入时间，重试省略时沿用原观测时间。自动重试建议显式指定轮次和幂等键，相同的原文内容返回原 ID 和 `replayed=true`，复用键更改内容或显式指定其他观测时间会报 `idempotency_conflict`。
- 原所属会话可用 `--session SID` 补录已结案任务。会话 ID 用于协作归属。运行中的任务要等轮次结束。补录保留结案、计划和排序，自动验收及交付仍依据原有证据。
- `status`、`report` 展示核验原文和更正历史。幂等键仅保存哈希，用于识别重试。面板和 `board --json` 汇总有记录的最高轮次，`prior_round` 标明历史轮次。同轮同一检查项出现不同有效结果时显示分歧（`conflicting`），不同检查项结果各异时显示 `mixed`。已更正和已撤回记录退出有效计数。
- 普通 `cleanup` 保留记录，`cleanup --purge` 和 `prune` 会随任务清除记录。`prune` 用任务更新时间和核验录入时间中较晚者计算保留期。共享目录中的旧版 `prune` 只看任务更新时间，可能提前清除刚补录的历史任务。

## 查询与判读

- `dispatch logs ID` 只读查看最新一轮的最后 20 条活动。用 `--round N` 选轮次，`--tail N` 改条数。只读该轮最近更新的非空 stdout 或 stderr 日志末尾最多 256 KiB。`--raw`、验证轮或未解析出活动时显示非空原始行；两种模式均尽力脱敏，每行最多 160 个字符。
- `dispatch stats --cwd DIR --text` 按已有项目目录筛选，匹配规范化后的 `source_cwd` 或 `cwd`，可叠加会话筛选。`--text` 输出紧凑文本摘要，省略则输出 JSON。

- `dispatch stats --days 7` 默认跨会话汇总；加 `--current-session` 只看当前主会话，或用 `--session SID` 指定会话。按本地自然日统计最近七天创建的任务，含今天、已结束任务及其全部脚本轮次。`by_day` 按立项日期归组，`by_agent` 按执行者汇总。完成率按执行状态计算，`full_flow` 按经历执行、验证和复核的任务统计最后一次实现后的验证与复核双通过率。耗时为各轮相加，含并行时间。分母为零时比率为 `null`。
- `stats` 只读已存元数据。`finalization_decisions` 统计与当前轮次匹配的最新终审，`unverified_acceptance_warnings` 反映复核原始告警。`applied_uncleaned_worktrees` 跨全部日期列出已回灌且尚未清理的工作树，按 `task_ids` 逐个用 `dispatch cleanup ID --dry-run` 核实。
- `list` 只列元数据；`--active-worktrees` 筛选未清理工作树。`status`（JSON）和 `report`（Markdown）默认只读 `state.json`，`last_observed_at` 为上次观察时间，已有证据的 `freshness` 为 `not_checked`。
- `board` 依据已存记录提示回灌待查、只读改动和审计不全。后两项覆盖全部轮次。`--details` 显示关注原因。
- `board`、`status` 和 `apply` 依据最近一次 `work` 或 `rework` 后各自最新的验证与复核轮次，提示零项测试、验证输出不完整、验收证据缺失、未验证项和结论矛盾。重跑后旧告警保留在历史轮次中。
- `--refresh` 读取工作区，计算累计变化和 `evidence_summary`。分别核对最近一次验证和复核的快照。`fresh` 表示观察到的内容仍一致，`stale` 表示已变化，`unknown` 表示无法证明一致（如工作区缺失、扫描不完整、轮内改动）。刷新与回灌以现场核对结果为准。
- 新复核轮次保存 JSON 文件的 `review_sha256`。`status --refresh` 和 `apply` 核对最新复核产物，`report --refresh` 逐轮核对并展示验收项与发现。文件缺失、损坏或内容变化时，分别提示 `review_artifact_missing`、`review_artifact_invalid` 或 `review_artifact_changed`，报告省略该轮详情。旧记录缺少摘要时仅做基本格式和结论检查。
- `diff` 实时对比立项基线，`--stat` 仅输出 JSON 摘要。立项时干净的路径若暂存内容和工作区不同，`diff` 与 Reviewer 提示会另列暂存区相对 HEAD 的差异。立项前已有改动的路径若发生暂存变化，脚本标记该变化，并按立项备份比对工作区内容。缺少备份时提示差异不可用。工作树清理前完成核对。
- 轮次执行错误或验证失败返回非零，复核仅 Schema 失败返回 `2`。`REQUEST_CHANGES`、`BLOCKED` 可正常退出；检查 `outcome`、`review.verdict`、`dod_checks`、`findings` 和告警，不能只看退出码。
- `status` 返回任务 `totals`（含 `rounds`、`duration_sec`、`cost_usd`、`models_used`），`report` 在顶部展示汇总。证据告警并入 `status` 的 `warnings`，在 `report` 顶部以 `WARNING` 列出，不单设 `evidence_warnings` 字段。`resume` 在任务锁忙时不读取 `state.json`，若 `progress.json` 有效则只读展示当前运行轮次阶段和心跳。

## 回灌与数据保留

`cleanup` 必须在 `ID` 与 `--applied` 中二选一。`dispatch cleanup --applied --dry-run` 批量预演当前主会话已结案、已回灌的工作树；加 `--all-sessions` 可跨会话。预演按可安全清理（`safe_cleanable`）、缺少交付指纹的旧任务（`legacy_applied`）和需人工核对（`needs_manual_review`）分组。确认后去掉 `--dry-run`，只清理复检仍安全的工作树，跳过活跃或锁定的任务。批量模式不会隐式启用 `--force`，也不接受 `--force` 或 `--purge`。

`cleanup ID --dry-run` 预演普通清理，输出 `cleanable`、`would_remove_worktree`、`status` 和 `reason`。检查拒绝原因和文件清单，尤其是缺少交付指纹的旧任务。预演与 `--force`、`--purge` 互斥，实际清理时重新核对现场。清理预演不修改任务状态、工作树、真实索引或仓库对象库；计算指纹时用临时索引和临时对象目录。`apply --dry-run` 不贴补丁，但 `build_worktree_patch` 只隔离索引，可能写入仓库对象库。

`apply` 汇总工作树相对基准的已提交、暂存、未暂存和非忽略未跟踪改动。二进制补丁上限 **10 MiB**，通过标准输入交给 Git，不写补丁文件。预演和实际回灌都会核对补丁路径。非空补丁遗漏净改动时，命令以 `patch_missing_paths` 拒绝回灌，并在 `missing_patch_paths` 中列出遗漏文件。

- `--dry-run` 检查通过后返回补丁摘要 `patch_sha256`。实际回灌时重新生成补丁，成功后返回 `applied_patch_sha256`，供主会话比对。源仓配置 `apply.whitespace=fix` 或 `strip` 时，本次应用采用 `warn` 保留空白，`error` 和 `error-all` 仍按配置检查。
- 其他主会话占用源仓时，预演提示 `workspace_conflict`，实际回灌会被拒绝。`collect` 也会检查目标目录的占用情况。源仓快照完整且补丁非空时，预演返回 `preview_sha256`。将它传给 `apply ID --expect SHA256`，写入前会重新核对补丁、源仓 HEAD 和 Git 可见的改动，出现 `preview_mismatch` 时重新预演。
- 预演和实写通过 `git ls-files --eol` 核对补丁路径。对工作树中由 Git 规范化的文本文件，优先按显式 `eol` 属性判定，只有 `text` 或 `text=auto` 时结合 `core.autocrlf` 和 `core.eol` 判断。预计换行会转换时提示 `eol_conversion`，检查失败时提示 `eol_check_unavailable`。即使补丁摘要一致，源仓文件字节也可能变化。
- `source_head_drifted` 提示源仓 HEAD 漂移，`source_dirty` 提示与补丁路径无重叠的其他改动数量。核对源仓依赖和基准差异。已有验证或复核证据为 `stale` 或 `unknown` 时，`warnings` 标明角色和轮次。
- **可显式放行（仅限主会话核对现场后）**：
  - `--allow-out-of-scope`：逐项确认越界改动有授权后放行。
  - `--allow-incomplete-audit`：仅当无 `running` 轮次且**当前现场观察**完整（`coverage=full`、`hash_skipped=false` 且能计算观察摘要）时，允许放行历史轮次的审计缺口，并在 `applied_overrides` 与 `warnings` 留痕。
  - `--allow-readonly-edits`：确认历史只读轮次意外改动已处置且当前差异符合预期后放行，并在 `applied_overrides` 与 `warnings` 留痕。
- 当前观察不完整时返回 `audit_incomplete` 和 `live_observation_complete=false`，不可放行。检查中工作树变化（`worktree_changed_during_apply`）或源仓状态变化（`target_changed_during_check`）时停止写入，核对后重新预演。
- **不可放行**：敏感路径、运行中轮次、当前现场观察不完整、补丁与源仓脏路径重叠、补丁超限、Git 检查冲突、交付状态为 `applying` 或结果不确定。保留现场，核对源仓与工作树，不要盲目重试。
- 真正写入前保存 `applying`、补丁 SHA-256 和目标路径。成功后标记 `applied`（同时保存 `applied_tree_fingerprint`、`applied_index_tree`、`applied_observation_sha256` 与 `applied_overrides`），Git 实写失败返回 `patch_apply_failed` 并标记 `uncertain`。
- 回灌后单独执行 `cleanup`。若已回灌脏工作树的 `HEAD`、原始磁盘观察指纹、工作树指纹和索引 tree 均与 `applied` 记录完全一致，且无忽略文件、无暂存与工作区不一致路径、无 submodule/嵌入仓库、无 `assume-unchanged`/`skip-worktree` 标志、无 Git clean filter，无需 `--force` 即可安全清理（内部禁用 hooks/fsmonitor，并在移除前紧邻复检忽略文件与原始磁盘指纹）。未交付脏改动、缺失历史指纹的旧脏任务、未交付 detached 提交、含忽略文件或交付后发生变化的工作树默认拒绝清理，并在输出中返回 `dirty_files` / `ignored_files` 明细（截断前 20 条）。先备份并确认可丢弃，才考虑 `--force`。`--purge` 还删除任务记录、日志和对应的 `.locks/task-<id>.lock`。
- 只要有轮次仍标记为 `running`，即使任务锁已释放，`cleanup` 也会拒绝清理。`--force` 和 `--purge` 同样受此限制。若父进程被强杀导致僵死，先运行 `dispatch reconcile ID`：仅在单条 `running` 轮次、任务锁空闲、`state.json` 与 `progress.json` 的 `child_seq` 严格匹配且 `child_pgid` 已退出时自动补拍快照并标为 `interrupted`（`error_kind=reconciled`，`audit_complete=false`）；若 `child_pgid` 仍存活（包括多条 `running` 记录场景），须先排查后显式加 `--terminate-child`（发送信号和升级 `SIGKILL` 前都会校验 `child_lstart`）；若无法证明全部子进程已停，须确认工作区无残留写入进程后显式加 `--confirm-stopped`。
- 状态、产物和工作树共用 `AGENT_DISPATCH_HOME`，默认 `~/.cache/agent-dispatch`。使用不与项目或仓库重叠的持久私有目录，避免直接清空缓存。先运行 `dispatch prune --older-than-days 7 --dry-run`，确认后去掉 `--dry-run`。默认 7 天，天数非负。活跃工作树、运行中、锁定或无法确认安全的任务都会保留。
- `prune` 默认清理当前主会话已 `finish` 的过期任务；无会话标识时仅清理无归属的过期任务。`dispatch prune --all-sessions --dry-run` 可跨会话预演，确认后去掉 `--dry-run`。跨会话模式默认要求脚本任务显式结案；加 `--include-unassigned` 可纳入未结案的过期无归属任务，其他保护不变。此选项必须与 `--all-sessions` 同用。过期的原生终态记录按同一会话范围清理，单独计入 `pruned_native_count`。`skipped_active_sessions` 列出仍在编排的任务，`skipped_other_sessions` 列出因归属不同而跳过的任务。

进度写入 stderr，`AGENT_DISPATCH_PROGRESS=0` 关闭，`AGENT_DISPATCH_HEARTBEAT_SEC` 默认 30 秒，设 0 关闭心跳。单流日志上限 50 MiB；`output_complete=false` 时 Agent 轮失败，验证保留命令退出码并告警。预览只尽力脱敏，原始日志、提示和模型输出可能含明文秘密，不直接分享。
