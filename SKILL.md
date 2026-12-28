---
name: agent-dispatch
description: >-
  主会话收到两个或更多可独立验收的功能、修复或文档时主动使用，即使每项都很小，默认并行派发值得分工的工作。
  批量文档写作和需要逐项判断的批量任务按工作量分组、按空位补派。也适用于复杂开发、重构、迁移、大范围审计和多方向调研。
  需求分析、方案设计、产品规划、架构设计、决策评估时主动使用。即使只问「帮我分析一下这个需求」「下一版做什么」，也先核对已有上下文，必要时在授权范围内只读查找相关工作区材料，再决定是否追问。主动分角度独立分析、交叉验证。
  支持原生 Subagent 及 claude、codex、agy、pi、opencode CLI，负责任务编排、集成、验证和独立只读复核。
  用户要求多 Agent 协作、独立复核、Git 工作树隔离或文件范围审计时使用。
  简单问答、单项低风险小修和机械批量替换默认直接完成。用户禁止派发或当前为子会话时不使用。
---

# Agent Dispatch

**仅主规划会话使用。** 如果你是被派发的子会话，或 `AGENT_DISPATCH_DEPTH` 已设置且非零或无效，不得激活本技能或调用脚本。用户要求独自完成或禁止派发时，由主会话直接处理。分工不得扩大授权范围，用户只要方案时仅做分析和规划。

## 主动判断与并行拆分

先按整个请求判断用户要分析、要实施，还是两者都要。只要有至少两个能独立推进、值得分工的方向，就默认并行派发，无需用户点名 Agent 或指定角度。单个开放问题可以分头查证，多项小功能可以分别开发。初查发现范围扩大时重新判断。

**按判断和验收成本决定是否拆分。** 例如 Web 筛选和 CLI 导出能各自实现、测试，即使改动都小也分开派发。同一修复与配套测试放在一起。简单问答、单项低风险小修、用一条规则即可完成的批量替换通常直接处理。遵守用户明确的协作或复核要求。

### 分析与决策

做需求分析、方案设计、产品规划、架构设计、决策评估、大范围审计或多方向调研时，先确定用户要做的决定。遵守用户限定的资料来源和访问范围，子会话沿用相同限制。

- **先找材料。** 遇到「这个需求怎么看」之类的指代，先核对对话、附件和指定材料。仍不清楚且可访问工作区时，追问前先只读查看当前目录和相关文档目录（如 `docs/`），按标题和正文核实候选。沿明确线索查阅相关反馈、现有实现和约束，够用就停。没有线索时不要递归遍历整个工作区。
- **判断是否需要追问。** 找不到对象或多个候选难以区分时，简述已有线索，请用户确认。对象明确就先分析，证据不全时说明假设，给出有条件的建议。若下一步判断依赖授权范围内无法核实的关键事实，或取舍必须由用户决定，只追问这一点。
- **主动选角度。** 从材料中找出会改变建议的关键问题。例如用户问某功能要不要排期，可以同时核实它能否解决实际痛点、现有约束下能否交付。按问题选择[分析角度](references/advanced.md#分析分工示例)，无需用户先列出维度。
- **独立判断。** 把同一目标、事实、约束和比较标准交给不同的只读子会话，分别调查互补问题。要求各自先给判断、依据、假设和可能推翻结论的证据，避免用其他人的结论引导首轮分析。
- **交叉验证。** 给出最终建议前，主会话汇总各方结果，回到原始材料核查关键结论，对分歧按相同标准比较，必要时定向补查。按证据取舍，不按票数决定。合成一份直接回答原问题的建议，说明重要取舍、适用条件和仍待确认的假设。
- **按请求交付。** 只问分析或方案时默认在对话中回答。要求保存报告时仅写约定的文档。用户同时要求实施且前置条件满足时，把结论转成范围和验收标准，再进入实施流程。

### 实施与交付

多个独立小功能、复杂开发、重构、迁移、批量文档写作和需要独立复核的高风险改动，主动安排协作。

1. **按结果拆分。** 首次编辑前列清各项交付物、验收标准、前置依赖和写入范围。共享接口先约定，每个共享文件只交给一个写入者。紧密耦合的修改和对应测试放在一起。
2. **分组。** 少量独立功能各自带测试。大量同类任务按共享资料、写入边界和预计工作量分组，重项单列、轻项合并。每组有明确的交付清单。批量写文档先统一受众、术语和结构，最后检查覆盖、重复和交叉引用。复杂改动无法拆开时安排单个 Worker 和独立 Reviewer。
3. **动态补位。** 按执行环境实际可用名额启动就绪组，优先处理耗时或阻塞后续工作的组。每完成一组立即补位，跳过阻塞项，主会话同时推进不重叠的工作。根据进度调整未派发的分组，遇限流降并发，不重复派发在途任务。见[分组与补位示例](references/advanced.md#分组与补位)。
4. **统一验收。** 主会话核对每项的实际结果与复核证据，按依赖顺序集成，再对照原始需求验证跨模块行为。向用户简述分工和集成结果。

并行前核对[工作区、依赖与回灌规则](references/advanced.md#并行派发与集成)。主会话负责拆分与调度，每次 `dispatch work` 只运行一个 Worker。

## 主会话进度

- `dispatch init` 自动按主会话归组。宿主未提供稳定标识时，在主会话首次派发时生成并记住一个唯一标识，后续每次调用都传同一个 `AGENT_DISPATCH_SESSION_ID`。不同主会话使用各自的标识，操作任务时只传自己的标识。明确接手其他会话或旧任务时执行 `dispatch attach TASK_ID`，只读查看用 `dispatch resume TASK_ID`。
- 使用 Ghostty 任务面板时，主会话在多步骤任务立项后、步骤切换时、`finish` 前用 `dispatch plan TASK_ID --done '已完成的步骤' --doing '正在做的步骤' --next '接下来的步骤'` 更新流程图。每次提交该任务的完整步骤，按顺序重复相应参数，省略空组。用简短的工作目标描述实际计划。各并行任务分别更新，运行轮次持锁时等本轮结束再更新。
- 用户询问进度或主动汇报时，默认直接在对话中只列本次会话仍在编排的任务，简述当前步骤、执行者、阻塞点和下一步。验证、复核和等待处理的任务也算在内。没有进行中的任务时直接说明。
- 脚本任务先用 `dispatch list --current-session` 获取任务 ID，按需用 `dispatch board --current-session` 看进度或用 `dispatch status TASK_ID` 核对轮次。原生轮次按本次会话的宿主记录补充。仅在用户明确要求时扩大到已结束任务、历史记录或全局看板。
- 用户使用 Ghostty 面板时，主会话可用 `dispatch bind --session SID` 关联当前终端。宿主已配置 `panel-hook` 时由事件登记原生任务。需要手动登记时，在原生子会话启动后执行 `dispatch native ID --status running --title '简短标题' --session SID`，结束时用同一 ID 和 SID 更新为 `completed`、`failed` 或 `cancelled`。面板记录仅供显示，实际结论按宿主记录核对。
- 终审交付或明确结束编排时执行 `dispatch finish TASK_ID`。仍待复核、返工或用户处理时保留在本次会话中。[会话筛选和接手规则](references/advanced.md#主会话归组)见进阶参考。
- 回顾使用情况时用 `dispatch stats --days 7`，按需加 `--current-session`。查看已回灌工作树积压时，逐个用 `dispatch cleanup TASK_ID --dry-run` 核实。

## 派发前选择执行方式

每轮派发前核对目标和权限。实施任务在首次编辑前规划 Worker、验证和 Reviewer 的完整流程。**原生轮次由主会话调用宿主工具，脚本只记录脚本执行的轮次。**

- 尊重用户明确指定的执行方式。需要逐轮审计、工作树回灌或并行写入时，从立项起全程使用下方 CLI 流程。无法满足用户明确指定的原生、并行等要求时，说明冲突并请用户选择，继续不受影响的工作。
- 未指定执行者且无需 CLI 留证的只读分析，优先并行派给当前宿主的原生子会话。无合适的只读执行者时由主会话分析，`--kind research` 不会限制 Worker 写入。纯分析在交叉验证后交付，跳过实施和回灌流程。
- 实施任务的 Worker 默认用 `claude`（Claude Code），Reviewer 默认用 `opencode`（OpenCode）。立项时用 `--worker` 和 `--reviewer` 分别指定，单轮用 `--agent` 覆盖。选择执行者不等于选择模型。
- 派发时不指定模型或推理强度，两者都由执行工具按自身配置和默认行为决定。原生 Subagent 不传 `model`、`effort`，CLI 不传 `--model`、`--effort`，也不通过配置或环境变量覆盖。
- 按当前宿主产品身份匹配目标 Agent。单个实施任务或并行只读任务同宿主且能力满足时优先原生 Subagent。实施或复核跨宿主、身份不明或能力不足时用 CLI。原生 Reviewer 须有独立上下文和工具或沙箱级只读限制。
- 全原生时跳过脚本立项，由主会话直接验证、核对差异并汇报。混合执行仅限同一原地工作区串行操作，**首次编辑前先 `dispatch init`**，验证用 `dispatch verify`。原生轮次替代对应的 CLI 命令，避免重复派发。

派发原生或混合任务时遵循[交接与续接规则](references/advanced.md#原生与混合派发)。以下示例展示全程 CLI 流程。

## 1. 选工作目录，明确验收标准

只在可信项目和配置中运行。默认原地工作，保护已有改动。Git 并行写任务各自用 `--worktree`，从指定提交创建独立的 **detached HEAD** 工作树，不复制本地未提交文件或忽略的依赖。工作树不提供安全沙箱，`--scope` 只做事后审计。

**非 Git 目录中的批量文档。** 在同一层级批量新建文件时，优先按组并行起草。每组用独立私有空目录和 `init --kind docs --git-isolated`，`--scope` 列出确切文件名。验证、复核后统一用 `collect` 预演并交付，详见[非 Git 文档并行交付](references/advanced.md#非-git-文档并行交付)。在非 Git 目录更新既有文档、需要子目录或无法隔离写入时，能分开的内容并行只读起草，由一位写入者统一落盘。

涉及 Git 推送、更新或冲突压测时，优先用 `init --git-isolated --cwd 私有临时目录`。把已检查的脚本和必要程序放入该目录，测试仓库与本地裸远端都建在其下。详见[Git 压测隔离](references/advanced.md#git-压测隔离)。

任务状态、日志和工作树默认存放在 `~/.cache/agent-dispatch`。有未交付文件时不能当作可丢弃缓存。同一项目的各主会话共用同一个 `AGENT_DISPATCH_HOME`，建议设为项目外的私有持久目录。

**原地写入前检查 `init` 的 `workspace_pending` 和 `warnings`。** 若其他会话占用工作区，只做规划或只读查看，改用独立工作树或等对方 `finish`。等待期间工作区有变化时重新立项。原生工具和外部进程直接写文件时绕过调度锁，混合任务也要遵守占用提示，避免同时写入同一仓库或重叠目录。

以下示例在技能目录运行；替换项目路径和验证命令。先检查 CLI、权限与状态目录，再立项。

```sh
dispatch() { PYTHONDONTWRITEBYTECODE=1 python3 scripts/dispatch.py "$@"; }
project=/path/to/project
dispatch doctor --cwd "$project"
dispatch init --cwd "$project" --kind code --title '修复空输入解析' \
  --scope 'src/parser.py,tests/test_parser.py' --worktree --spec-file - <<'EOF'
目标：空字符串返回空列表，合法输入结果不变。
范围：只改解析器和对应测试；不改依赖，不执行 Git 写操作。
验收：新增空字符串回归用例，原有解析测试全部通过。
验证：PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_parser
EOF
```

记录返回的 `task_id`。`--kind` 可选 `general`（默认，含迁移）、`code`、`docs`、`research`。文档或调研应写明交付位置、参考来源和事实核查标准。非 Git 复核依据变更清单和最终内容，不能还原修改前文本或已删除内容。

## 2. 执行、验证、独立复核

```sh
id='替换为返回的 task_id'
dispatch work "$id"
dispatch verify "$id" --readonly --cmd 'PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_parser'
dispatch review "$id" --focus '核对空输入与已有合法输入的兼容性'
```

逐轮检查结果再继续。需另派人写测试时，可在验证前运行 `dispatch work "$id" --agent agy --extra '只补充解析测试，不改实现'`。这是第二轮 Worker，`--extra` 只追加提示，不提供独立测试权限或更窄的文件范围。

- `verify` 可选，由脚本直接执行主会话审核过的 shell 命令，记录真实退出码。Reviewer 使用 CLI 尽力只读策略；它和 `verify --readonly` 都通过前后快照查找意外修改，不提供操作系统级隔离。
- 先看 `status`、`error_kind`、`exit_code`。执行失败时不采信结论。再看 `warnings`、`observation` 和命令结果，留意零项测试、验收证据缺失和结论矛盾。复核还需 `schema_valid=true`，并逐项检查 [验收 JSON](resources/review-schema.json) 中的证据。
- Agent 超时或失败时检查 `diagnosis` 和实际差异。上游限流或服务错误时退避、降低并发或切换 Agent。有进展的长任务可缩小范围或增加超时。缺少进展时先查进程和日志。重试前确认已落地的改动，避免重复写入。
- `PASS` 进入终审；`BLOCKED` 先解除阻塞；`REQUEST_CHANGES` 由主会话筛选真实缺陷与未达标项，再返工。两轮仍未通过时，主会话介入排查或请用户裁决。

```sh
dispatch rework "$id" --feedback '补齐空字符串断言，保留原有合法输入用例。'
dispatch verify "$id" --readonly --cmd 'PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_parser'
dispatch review "$id" --resume
```

`rework` 默认尝试续接最近一次 `work` 或 `rework`，包括补测试的 Worker。核对 `resumed_from_round`；用 `--agent` 指定执行者，`--fresh` 明确新开会话。`review --resume` 只尝试续接最近一次复核。

## 3. 终审、交付、清理

```sh
dispatch status "$id" --refresh
dispatch diff "$id"
dispatch report "$id" --refresh
```

`status` / `report` 默认只读已存状态，`last_observed_at` 是上次观察时间，`freshness=not_checked` 表示尚未核对现场。终审用 `--refresh` 核对工作区和复核 JSON。分别检查验证与复核的时效，遇到 `stale`、`unknown` 或 `review_artifact_*` 告警时先排查、按需重跑。`diff` 实时显示差异，留意单列的暂存改动。

主会话可用 `dispatch finalize "$id" --decision accepted --evidence '补验方法和结果'` 记录终审。补齐 `UNVERIFIED` 项时加 `--resolve N`，N 为本轮复核 `dod_checks` 从 1 开始的原始序号。返工或阻塞分别用 `changes_requested`、`blocked`。新轮次或现场变化后重新核对并终审。

原地任务无需回灌。非 Git 草稿按清单 `collect`，核对实际文件后逐项 `finish`。以下 `apply` 和工作树清理流程仅用于 Git 工作树。先审阅实际差异、范围、只读异常和验收证据。**验证与复核结论仅供决策，`apply` 不强制通过。**

```sh
dispatch apply "$id" --dry-run
dispatch apply "$id" --expect "$preview_sha256"
```

预演时检查 `workspace_conflict` 和 `warnings`，留意源仓其他改动、验收证据和换行转换。将返回的 `preview_sha256` 传给 `--expect`，核对补丁和源仓现场。回灌后比对预演的 `patch_sha256` 与实写的 `applied_patch_sha256`，在源仓核对交付结果。若有 `eol_conversion`，按需复验依赖文件字节的行为。最后单独运行 `dispatch cleanup "$id"`：若工作树与已回灌补丁指纹一致且无忽略文件，无需 `--force` 即可安全清理；若拒绝清理，先查看返回的 `dirty_files` / `ignored_files` 并保留现场。若运行中进程被强杀导致 `running` 僵死，先用 `dispatch reconcile "$id"` 检查并恢复。向用户说明实际变更、验证结果、复核与返工情况、交付位置及残余风险。
