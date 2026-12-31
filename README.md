# Agent Dispatch

**你只需说明目标，主会话会主动判断哪些问题值得分头查证，哪些工作可以并行完成。**

> [!IMPORTANT]
> **仅主规划会话使用。** 如果你是被派发的子会话，或环境变量 `AGENT_DISPATCH_DEPTH` 已设置且非零或无效，不得激活本技能或调用脚本。

| 你的请求 | 主会话怎么分工 | 交付结果 |
| --- | --- | --- |
| 订单页有必要做批量导出吗？ | 分头核对用户场景、现有导出能力和实现成本，查证不同判断的依据 | 给出建议、取舍和仍需验证的假设，默认不改文件 |
| 给订单页增加批量导出 | 先约定接口，再并行开发后端导出和前端交互，分别测试和独立复核 | 集成后验证完整导出流程 |
| 给 Web 订单页加状态筛选，给 CLI 加 CSV 导出 | 即使两项改动都小，也按独立功能并行开发，各自带上测试 | 分别验收筛选结果和导出格式 |
| 给每个模块写一份使用手册 | 统一受众和术语，按主题和工作量并行起草，有空位就补派下一组 | 合并检查遗漏、重复和交叉引用，交付整套手册 |

技能的[触发条件](SKILL.md#主动判断与并行拆分)写在 `SKILL.md` 中。宿主能读取技能描述并允许自动选择时，无需预先配置个人规则或点名 Agent。需求分析、方案设计、产品规划、架构设计和决策评估都可以[按问题并行分析](references/advanced.md#分析分工示例)。简单问答、单项低风险小修、机械批量替换或明确要求单人完成的任务由主会话直接处理。

主会话负责[分组与补位](references/advanced.md#分组与补位)，每次 `dispatch work` 只运行一个 Worker。Git 项目[并行写入各用独立工作树](references/advanced.md#并行派发与集成)。普通目录也能[并行新建文档](references/advanced.md#非-git-文档并行交付)，各组在私有目录起草，独立只读复核后统一交付。

[三个核心角色](#三个核心角色) · [运行方式](#三种运行方式怎么选) · [快速开始](#快速开始全程-cli-最小闭环) · [流程图](#从头到尾怎么跑) · [12 节点详解](#12-个流程节点大白话详解) · [后台 8 步](#每干一轮后台偷偷帮你做哪-8-件事) · [安全闸门](#安全闸门什么情况会拦住你) · [常用小工具](#平时还会用到的-12-个小工具) · [Agent 策略与项目结构](#支持的-agent-策略与项目结构)

---

## Ghostty 会话面板（macOS）

使用支持 Agent Dispatch 的 GSToolbar 时，点击 Ghostty 标题栏最右侧的「任务」显示或隐藏面板。点击面板外部，或切换标签页、焦点分屏、窗口、应用或 macOS 桌面时，面板自动关闭。按钮和工具栏一起随 Ghostty 启停。工具栏构建时会从本仓库的 `macos/` 编译面板并打包任务脚本。

也可在仓库根目录构建并单独打开面板。需要 macOS 13 或更高版本、Ghostty 1.4、Xcode Command Line Tools 提供的 Swift 和 Python 3。

```sh
bash macos/build.sh
open ".tmp/Dispatch Panel.app"
```

首次打开时允许 GSToolbar 或独立运行的 Dispatch Panel 自动化访问 Ghostty。面板每半秒检查当前窗口、标签页和焦点分屏，任务约每两秒更新。面板显示已保存的结果，现场核验用 `dispatch status TASK_ID --refresh`。

- **跟随当前会话**（默认）。`init`、`plan`、`attach` 和 `native --status running` 会尝试关联调用方的终端。面板同时核对设备名、前台进程和启动时间，再按主会话 ID 筛选。同目录的其他会话各自独立。未关联时显示空面板。
- **固定当前会话**。切换窗口或分屏后，再次打开面板仍显示固定会话。通过顶部菜单切回跟随。
- **全部任务**。包含历史记录。后台服务、旧版脚本或远程工具可能缺少本机终端信息。先在 Ghostty 选中目标分屏，再从面板的全部任务中搜索项目、任务或会话 ID，展开一条任务，点「关联到当前分屏」。该操作只更新面板映射。前台进程退出后映射失效。

应用内置构建时的脚本副本。更新源码后退出应用，重新构建并打开。默认读取 `~/.cache/agent-dispatch`。若 CLI 使用自定义目录，请在启动应用时也传入相同的绝对路径，例如 `open --env AGENT_DISPATCH_HOME=/path/to/state ".tmp/Dispatch Panel.app"`。

Codex 后台服务执行派发命令时，脚本可能无法从父进程找到终端。此时脚本按当前会话 ID 只读查询 Codex 本地索引，结合 Ghostty 的完整标题「会话名称 | 项目目录名」、工作目录和前台 Codex 进程核对分屏。首次查询可能需要允许派发进程自动化访问 Ghostty。同项目会话重名、标题自定义、索引不可用或关联冲突时，任务照常保存，命令会提示通过「全部任务」手动关联。

### 会话任务流程图

跟随或固定会话时，点击带箭头的任务标题可展开计划、实际轮次、文件审计和验收记录。「计划 5/5」表示主会话勾完了五个步骤。「已执行」表示执行轮已完成，绿色通过状态需要验证、复核或终审记录。顶栏计数区分「进行中 / 返工 / 待处理」。运行期间出现需处理的告警时，任务同时计入「进行中」和「待处理」。

展开卡片的「业务核验」行单独展示主会话或用户的实测结果。比如执行轮失败后，主会话可以补录 H5 实测证据，任务徽标仍显示原执行结果。核验详情见 `status` 或 `report`。[录入、更正与撤回示例](references/advanced.md#业务核验)

普通非 Git 目录中的可写执行轮仅因文件数或哈希预算等资源上限而缺少部分审计证据时，面板显示灰色「文件审计受限」。此时只能确认已覆盖的部分，交付和终审仍按完整审计要求检查。遇到读取失败、原因不明或只读检查覆盖不足，面板显示「审计不全」。

返工使用靛蓝配色、循环图标与回环分隔条（含触发原因和续接轮次），六轮及以上长流程默认折叠安全历史并保留当前周期及未解决阻塞。超过 3 天未更新且无运行轮次、无高危阻塞的未结束任务自动折叠进「较早未处理」分组，不计入顶栏「待处理」。展开卡片或分组头可内联确认「结束编排」或「归档全部」（调用可逆的 `dispatch finish`，保留工作树与审计记录）。已结束的任务排在下方。没有进行中的编排时，面板默认展示最近结束的任务流程。

主会话在立项后用 `plan` 记录实际步骤。每次更新都替换这项任务的完整计划，三种参数均可重复或省略，至少提供一个步骤。

```sh
python3 scripts/dispatch.py plan "$id" --done '确认需求' --doing '实现界面' --next '验证交互' --next '交付'
python3 scripts/dispatch.py board --json --current-session --include-finished
```

在 `finish` 前更新最后一次进度。结束时仍在进行或等待的步骤会显示为「未完成」。旧任务按已保存的轮次展示，原生子任务显示宿主登记的状态。

### 同一个终端进程切换会话与原生子任务

在同一个前台进程内新建或恢复会话时，宿主可以在会话开始时执行 `python3 /绝对路径/scripts/dispatch.py bind --session SID`。能追溯到该终端的前台命令也会在立项、更新计划或接手任务时切换关联。Codex 后台派发可更新同一分屏上由它自动建立的关联。手动关联和旧版关联需要在面板里手动切换。

支持相应命令 Hook 的宿主也可将以下事件接到 `panel-hook`。例如将下列条目合并到 Codex 的 `hooks.json`，把 `/path/to/agent-dispatch` 替换为本仓库的绝对路径，并在宿主中启用。会话事件更新终端映射，子任务事件记录启动和结束。子任务使用父会话 ID。自动关联需要 Hook 能追溯到运行在 Ghostty 中的前台进程。

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "python3 -B '/path/to/agent-dispatch/scripts/dispatch.py' panel-hook"}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python3 -B '/path/to/agent-dispatch/scripts/dispatch.py' panel-hook"}]}],
    "SubagentStart": [{"hooks": [{"type": "command", "command": "python3 -B '/path/to/agent-dispatch/scripts/dispatch.py' panel-hook"}]}],
    "SubagentStop": [{"hooks": [{"type": "command", "command": "python3 -B '/path/to/agent-dispatch/scripts/dispatch.py' panel-hook"}]}]
  }
}
```

也可以由主会话显式登记。原生记录单独存于状态目录的 `.native/`，供面板和 JSON 看板使用。首次用 `--status running` 和非空 `--title` 登记，`--cwd` 指定已有项目目录（默认当前目录，更新时不改变）。按会话查询时，运行中记录默认可见，结束后通过 `--include-finished` 查看。

```sh
python3 scripts/dispatch.py native agent-123 --session demo --status running --title '检查筛选条件' --agent Codex --cwd "$PWD"
python3 scripts/dispatch.py board --json --session demo
python3 scripts/dispatch.py native agent-123 --session demo --status completed
```

## 三个核心角色

| 角色 | 职责 |
| --- | --- |
| **主会话**（拍板的） | 定目标、划定允许改哪些文件，最后看证据决定合不合回。 |
| **Worker**（干活的） | 按要求改代码或文档，支持 `claude` / `codex` / `agy` / `pi` / `opencode`（默认 `claude`）；不能自己打分，也不提交 Git。 |
| **Reviewer**（质检员） | 默认用 `opencode`，只看不改，逐条对照标准，只给「通过 / 打回 / 卡住了」（`PASS` / `REQUEST_CHANGES` / `BLOCKED`）。 |

---

## 三种运行方式怎么选

| 运行方式 | 一句话说明 | 适用场景 |
| --- | --- | --- |
| **全托管（CLI）** | 每一步都由脚本记账、干活前后自动拍照。 | 逐轮审计、Git 工作树并行开发、非 Git 目录分组新建文档或隔离本地 Git 压测。 |
| **半托管（混合）** | 只在原目录里一步步串行干活（不开副本）。**第一次改文件前必须先 `dispatch init`**；干活、返工、质检可在「脚本」与「本机子会话」之间混搭，测试和结案交给脚本留底。 | 想复用本机子会话速度，同时保留脚本的 `verify` 留证与基线记录。 |
| **轻装（全原生）** | 不走脚本也不记账，跳过查环境、建档、合回、清理、结案和急救。主会话直接找同宿主原生 Subagent 干活和只读质检。 | 单任务或并行只读任务、同宿主能力满足时的简单场景。 |

> [!TIP]
> 派发原生或混合任务时，交接、续接与身份匹配规则详见 [references/advanced.md](references/advanced.md#原生与混合派发)。

---

## 快速开始（全程 CLI 最小闭环）

在仓库目录中分步运行以下示例（替换为你的项目路径、允许范围与验证命令）。如果宿主未提供[主会话标识](references/advanced.md#主会话归组)，先为本次会话设置唯一且固定的 `AGENT_DISPATCH_SESSION_ID`，否则无法 `finish`。

```sh
dispatch() { PYTHONDONTWRITEBYTECODE=1 python3 scripts/dispatch.py "$@"; }
project=/path/to/project

# 0. 先查环境
dispatch doctor --cwd "$project"

# 1. 立项建档（加 --worktree 开独立副本，避免改乱原目录）
dispatch init --cwd "$project" --kind code --title '修复空输入解析' \
  --scope 'src/parser.py,tests/test_parser.py' --worktree --spec-file - <<'EOF'
目标：空字符串返回空列表，合法输入结果不变。
范围：只改解析器和对应测试；不改依赖，不执行 Git 写操作。
验收：新增空字符串回归用例，原有解析测试全部通过。
验证：PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_parser
EOF

# 2. 派人干活 → 3. 跑测试（可选） → 4. 换人质检
id='替换为返回的 task_id'
dispatch work "$id"
dispatch verify "$id" --readonly --cmd 'PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_parser'
dispatch review "$id" --focus '核对空输入与已有合法输入的兼容性'

# 如被打回（REQUEST_CHANGES），返工并重测复核：
# dispatch rework "$id" --feedback '补齐空字符串断言，保留原有合法输入用例。'
# dispatch verify "$id" --readonly --cmd 'PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_parser'
# dispatch review "$id" --resume

# 5. 最终拍板（刷新证据时效、看实时差异、记录终审）
dispatch status "$id" --refresh
dispatch diff "$id"
dispatch report "$id" --refresh
dispatch finalize "$id" --decision accepted --evidence '验证与复核通过，已核对差异'

# 6. 合回主目录（仅 --worktree 任务；先预演拿指纹再实写）
dispatch apply "$id" --dry-run
# 确认无占用冲突并核对预演结果；没有 preview_sha256 时不要继续实写
preview_sha256='替换为预演返回的 preview_sha256'
dispatch apply "$id" --expect "$preview_sha256"
# 确认 applied=true，核对 applied_patch_sha256 与预演的 patch_sha256 及源仓实际改动

# 7. 清掉副本（先预演再清理） → 8. 正式结案
dispatch cleanup "$id" --dry-run
dispatch cleanup "$id"
dispatch finish "$id"
```

---

## 从头到尾怎么跑

```mermaid
flowchart TD
    doctor["先查环境 · doctor"]
    subgraph main_flow["主线：正常走完"]
        init["1. 立项建档 · init"]
        work["2. 派人干活 · work"]
        verify["3. 跑测试 · verify（可选）"]
        review["4. 换人质检 · review"]
        final["5. 最终拍板 · status / diff / report / finalize"]
    end
    subgraph recover["干活中断卡死了"]
        reconcile["卡死急救 · reconcile"]
    end
    subgraph branch_fix["没通过怎么办"]
        rework["打回返工 · rework"]
        blocked["先解卡点 · BLOCKED"]
    end
    apply["6. 交付 · apply / collect"]
    subgraph closeout["验收完收尾"]
        cleanup["7. 清掉副本 · cleanup"]
        finish["8. 正式结案 · finish"]
    end

    doctor -.-> init
    init --> work
    work --> verify
    work -.->|"没测试可跳过 / 可多轮"| review
    verify --> review
    review -->|"PASS · 通过"| final
    review -->|"REQUEST_CHANGES · 打回重改"| rework
    rework -->|"改完重测"| verify
    review -->|"BLOCKED · 卡住了"| blocked
    work -.->|"中途强杀卡死"| reconcile
    rework -.->|"中途强杀卡死"| reconcile
    final -->|"工作树或私有草稿"| apply
    apply -->|"Git 工作树合回后"| cleanup
    apply -->|"非 Git 文档交付并核对后"| finish
    cleanup -->|"收尾"| finish
    final -->|"原目录直达"| finish
```

**质检结论三条分支：**

| 质检结论 | 走向说明 |
| --- | --- |
| `PASS`（质检通过） | 主会话终审，按工作区选择原地验收、合回 Git 工作树或交付非 Git 草稿，核对后结案。 |
| `REQUEST_CHANGES`（打回修改） | 主会话筛出真问题后退回返工（`rework`），接着刚才的活继续改，改完再跑测试、重新质检。 |
| `BLOCKED`（遇到卡点） | 碰到权限、环境或需求矛盾等硬卡点；先由主会话排查，解决不了就请用户拍板，千万别直接当通过合回。 |

> 原地任务跳过第 6、7 步，确认没问题后直接结案。轻装模式没有脚本任务记录，跳过体检、建档、合回、清理、结案和急救。

---

## 12 个流程节点大白话详解

### 先查环境 · `doctor`

- **大白话**：正式开工前先做个“体检”：看看电脑上装了哪些 AI 工具、默认用什么模型、权限是不是太松、放记录的文件夹有没有不小心塞进项目里。
- **新手只要记住**：
  - 换了个新项目或第一次用时，先跑一次最省心。
  - 发现以前有没删掉的副本，它会直接提醒你去查。
  - 这个操作只读不改，放心随便跑。
- **命令入口**：
  - 全托管（CLI）/ 半托管（混合）：`dispatch doctor [--cwd DIR]`
  - 轻装（全原生）：跳过（完全不用脚本和记录文件夹）。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `tools` | `claude`、`codex`、`agy`、`pi`、`opencode`、`git` 的路径与 `--version` |
| `configured_models` | 只读检测配置中的默认模型（如 Claude 用户设置、Codex 的 `config.toml`、AGY 的 `settings.json`）；未识别为 `null`，不代表实际轮次一定使用该模型 |
| `session` | `detected` / `source` / `session_id`（无效时写入 `warnings`） |
| `claude_default_permission_mode` | 按 local / project / user 检测；`bypassPermissions`、`acceptEdits` 及默认回退到 `acceptEdits` 的情形会告警 |
| `state_root_overlaps_workspace` | `AGENT_DISPATCH_HOME` 或默认缓存是否与工作区 / 仓库重叠 |
| `schemas.review` / `cache_stats` | Schema 合法性、任务数、活跃工作树数与体积（>200 MB 告警） |

**实现规则**

- `doctor` 不测试实际工具权限。派发时 Claude 复核使用 `--safe-mode` 和 `--tools Read,Glob,Grep`，Codex 使用 `--no-daemon`，AGY 使用 `--no-server`。详见[默认权限策略](#默认权限策略)。
- 可用 `dispatch list --active-worktrees` 核查告警中提到的未清理副本。
- 状态目录体积遍历上限为 10,000 个条目，超限时 `size_truncated=true`。

</details>

---

### 1. 立项建档 · `init`

- **大白话**：开工前先把规矩立下来：写清楚要做什么、允许动哪些文件，然后给当前文件夹拍一张“初始合影”。如果怕改乱原目录，加个开关就能另开一份独立副本。
- **新手只要记住**：
  - Git 项目同时开发多个功能时，各自开独立副本（`--worktree`）。
  - 多个主会话共用同一个 `AGENT_DISPATCH_HOME`，各自使用独立的会话标识。操作别的会话或旧任务前先用 `dispatch attach ID` 接手。
  - 若 `init` 返回 `workspace_pending=true`，可以排计划、看进度。写入前改用独立工作树，或等占用方 `finish`。等待时目录发生变化就重新立项。外部程序和原生工具直接编辑时也要错开写入。
  - 涉及 Git 推送、更新或冲突压测时，改用 `--git-isolated --cwd 私有临时目录`（与 `--worktree` 互斥），隔离全局配置和外部仓库。
  - 半托管模式一定要在 **第一次改文件之前** 建档，晚了就拍不到最初状态。
  - 在非 Git 目录中，批量新建文档时每组用独立私有空目录，指定 `--kind docs --git-isolated` 和完整文件名清单。更新该目录的既有文件时，可并行只读起草，由一个写入者统一落盘。
- **命令入口**：
  - 全托管（CLI）：`dispatch init --cwd DIR --title … --spec-file - [--kind code] [--scope …] [--worker claude] [--reviewer opencode] [--worktree --base-ref HEAD | --git-isolated]`
  - 半托管（混合）：`dispatch init --cwd DIR --title … --spec-file - [--scope …]`（第一次改文件前必须先跑）
  - 轻装（全原生）：跳过（不建档、不拍初始照，直接让子会话开工）。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `task_id` | 后续命令的 ID；自定义须唯一，限 64 个 ASCII 字符 |
| `kind` | `general`（默认，含迁移）、`code`、`docs`、`research` |
| `default_worker` / `default_reviewer` | 新任务默认由 `claude` 执行、`opencode` 复核，已有任务沿用立项时保存的配置 |
| `scope` | CLI 传入逗号分隔的 glob 或前缀，落盘为字符串列表；只做事后审计 |
| `subrepo_count` | 多仓库目录中新建的任务显示已采集的 Git 仓库数量，含递归检出的子模块。仓库外的普通文件计入 `baseline_file_count`。 |
| `main_session_id` | 依次取 `--session`、`AGENT_DISPATCH_SESSION_ID`、`CODEX_THREAD_ID`、`CODEX_SESSION_ID`、`OPENCODE_SESSION_ID`、`ANTIGRAVITY_ROOT_CONVERSATION_ID`、`ANTIGRAVITY_CONVERSATION_ID` |
| `use_worktree` / `worktree.apply_state` | 默认 `false` 原地；`true` 时初始 `pending` → `applying` → `applied` 或 `uncertain` |
| `--git-isolated` | 与 `--worktree` 互斥，要求显式 `--cwd` 且非 Git 仓库/子目录；启用 `GIT_ALLOW_PROTOCOL=file` 并禁用全局与系统配置 |

**实现规则**

- 状态目录默认 `~/.cache/agent-dispatch`；有未交付文件时勿当缓存清空，建议 `AGENT_DISPATCH_HOME` 指向项目外的私有持久目录。
- 多个仓库放在同一个普通目录时，直接对父目录运行 `init`。新任务按仓库和子模块分别记录改动，路径相对父目录。共用状态目录的 CLI 和工具栏需一起升级，旧版会跳过 v3 任务的工作区占用。详见[范围与观察盲区](references/advanced.md#范围与观察盲区)。
- `--worktree` 从 `--base-ref`（默认 `HEAD`）以 detached HEAD 检出，不创建任务分支。
- `--git-isolated` 仅作用于继承环境的 Git 进程，测试仓库与本地裸远端都建在私有临时目录内。详见 [references/advanced.md](references/advanced.md#git-压测隔离)。

</details>

---

### 2. 派人干活 · `work`

- **大白话**：把任务交给干活的 AI 去改代码、补测试或写文档。它干活前脚本会拍张照，干完再拍张照，所以到底改了哪些文件一清二楚。需要的话可以连派好几轮。
- **新手只要记住**：
  - 干活的人 **不能自己给自己打分**，也不能偷偷提交 Git。
  - 写完代码想再喊另一个 AI 专门补测试？直接在跑测试前再派一轮 `work` 就行。
  - 想让 OpenCode 干活，用 `dispatch work ID --agent opencode`。想让新任务的执行和复核都用 OpenCode，立项时加 `--worker opencode` 即可。
  - 超时或失败时，先看 `diagnosis`（如限流、有进展超时、无进展超时）和实际差异，避免重复写入。
- **命令入口**：
  - 全托管（CLI）：`dispatch work ID [--agent AGENT] [--model M] [--effort E] [--permission-mode P] [--extra "…"] [--timeout 900]`
  - 半托管（混合）：`dispatch work ID [--agent AGENT]`，或直接用宿主 Subagent 工具。
  - 轻装（全原生）：直接调宿主 Subagent 工具，把需求、目录、范围和验收标准说清楚。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `rounds[-1].status` | `running` → `completed` / `failed` / `timeout` / `interrupted`（`timeout` 为独立状态） |
| `exit_code` / `error_kind` | 进程退出码与错误分类：`process`、`protocol`、`schema`、`timeout`、`interrupted`、`execution`、`audit` |
| `diagnosis.kind` / `diagnosis.advice` | 失败或超时时的原因分类：`upstream_429`、`upstream_5xx`、`timeout_progress`、`timeout_no_progress`、`protocol_failure`、`process_failure` 及处理建议（基于有限日志，不能替代退出码） |
| `session_id` | 供 `rework` 默认续接；新 `work` 默认不续接 |
| `observation.touched_files` | 轮前后快照对比出的改动 |
| `warnings` / `output_complete` | 留意 `out_of_scope_files`、`permission_denials` 和 Git `HEAD` 变化；Agent 输出不完整时 `output_complete=false`，即使退出码为 0 也不能采信 |

**实现规则**

- `--agent` 接受小写名 `claude`、`codex`、`agy`、`pi`、`opencode`，默认超时 900 秒。
- `--extra` / `--extra-file` 只追加本轮提示，不改变权限或缩小文件范围。
- 上游限流（`upstream_429`）或服务异常（`upstream_5xx`）时退避、降并发或切换 Agent；`timeout_progress` 可缩小范围或加超时；`timeout_no_progress` 先查进程与日志。
- 原生子会话必须禁止递归调用本技能、再派发或执行 Git 写操作。

</details>

---

### 3. 跑测试（可选）· `verify`

- **大白话**：由脚本替你真刀真枪地跑一遍测试或检查命令，把“到底通没通过”和真实输出原原本本记下来，等会直接交给质检员看。没测试命令也可以跳过。
- **新手只要记住**：
  - 这一步是 **可选的**——纯文档或没自动化测试时，可以走虚线直接去质检。
  - 加 `--readonly` 能顺便盯着测试命令有没有不小心乱改你的源码。
  - 如果测试输出写着 `Ran 0 tests`（压根没跑到用例），它会提醒你别被假绿灯骗了。
- **命令入口**：
  - 全托管（CLI）：`dispatch verify ID --cmd "…" [--cmd "…"] [--readonly] [--timeout 300]`
  - 半托管（混合）：`dispatch verify ID --cmd "…" [--readonly]`（推荐用脚本留证）。
  - 轻装（全原生）：主会话自己直接跑验证命令，记下退出码和输出。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `commands[].outcome` | `PASS` / `FAIL` / `ERROR`（超时或中断记 `ERROR`） |
| `status` / `exit_code` | 轮次 `status` 为 `completed` / `timeout` / `interrupted` / `failed`；正常跑完取首个非零退出码（全通过为 `0`），超时 `124`，信号中断为 `128 + 信号编号`（如 Ctrl+C 为 `130`）；命令级另记 `timed_out`、`interrupted` |
| `warnings` | `zero_tests`（匹配 `Ran 0 tests` 等）、`output_complete=false`、`--readonly` 下的 `unexpected_edits` |
| `freshness` | 之后用 `status --refresh` 核对证据时效 |

**实现规则**

- `--timeout` 为正整数秒，每条 `--cmd` 默认超时 300 秒；按顺序用 `/bin/sh -c` 执行，只运行主会话审核过的命令。
- 每条命令的 stdout / stderr 日志各最多 50 MiB，状态记录中每个流的末尾预览最多 16,000 字节；传给 Reviewer 时 stdout / stderr 各取末尾最多 2000 字符，失败命令放宽到 4000 字符。

</details>

---

### 4. 换人质检 · `review`

- **大白话**：另找一个只看不改的 AI 当质检员，把刚才的改动、测试结果和最初标准摆到它面前，让它逐条验收，只许给出三个结论：通过、打回重改、或者卡住了。
- **新手只要记住**：
  - 它必须独立于干活的 AI，不能让同一个人“既当球员又当裁判”。
  - 改动特别大（超过 6 万字符）时，脚本会自动优先把业务代码的差异给质检员看。
  - 质检员如果偷改了文件，或者答非所问没按格式交报告，结论都不会被采信。
- **命令入口**：
  - 全托管（CLI）：`dispatch review ID [--agent AGENT] [--focus "…"] [--resume] [--timeout 600]`
  - 半托管（混合）：`dispatch review ID [--focus "…"]`，或用宿主只读子会话。
  - 轻装（全原生）：另开一个没有写权限的宿主只读子会话做独立复核。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `review.verdict` / `outcome` | CLI 输出位于 `review.verdict`，落盘在 `rounds[-1].outcome`（`PASS` / `REQUEST_CHANGES` / `BLOCKED`） |
| `schema_valid` | 必须为 `true` 才可采信；仅 Schema 失败时 `status=failed`、`error_kind=schema`，进程退出码为 `2` |
| `review_sha256` | 复核 JSON 文件摘要（`artifacts.review`）；`status --refresh`、`report --refresh` 与 `apply` 会核对 |
| `observation.unexpected_edits` | 只读策略下被改动的文件 |
| `warnings` | `review_evidence_missing`、`verdict_inconsistency`、`verdict_advisory`、`verify` freshness 等 |

**实现规则**

- 验收报告结构见 [resources/review-schema.json](resources/review-schema.json)。
- 默认超时 600 秒；只读靠 CLI 尽力限制加事后快照发现意外修改，不是操作系统级沙箱。
- diff 超过 60,000 字符时按文件公平分配预算，后置 lockfile 与生成文件，末尾列出被截断或省略路径。
- `--resume` 仅在同任务、同目录、同 Agent、同只读策略、上一轮 `completed` 且有 `session_id`、Schema 合法、审计完整且无意外修改时续接；否则记录 `review_resume_fallback`。

</details>

---

### 打回返工 · `rework`

- **大白话**：质检员挑出真问题时，把这些具体意见整理好退回给干活的 AI。它默认接着刚才的聊天记忆继续改，不用从头解释，之前的改动也都会留着。
- **新手只要记住**：
  - 返工 **不会** 清空你工作区里已有的修改。
  - 改完之后记得重新跑测试、再找质检员复查一遍。
  - 如果打回两轮还是过不了，别硬循环了，主会话自己介入或请你来拍板。
- **命令入口**：
  - 全托管（CLI）：`dispatch rework ID --feedback "…" [--agent AGENT] [--fresh]`
  - 半托管（混合）：原来用宿主就继续找它；想从宿主切回脚本，加 `--agent AGENT --fresh`。
  - 轻装（全原生）：继续找刚才那个宿主子会话；找不到了就新开一个并补全背景。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `resumed_from_round` | 实际续接的轮次；无法续接时检查 `rework_resume_fallback` |
| `rounds[-1]` | 新的 worker 记录；后续 `verify` / `review` 再各自追加 |
| `status` / `exit_code` | `completed` / `failed` / `timeout` / `interrupted` 与真实退出码 |

**实现规则**

- 默认沿用最近一次 `work` / `rework` 的 Agent 与（同 Agent 时的）权限策略；切换 Agent 或显式 `--fresh` 时不续接旧会话。
- 失败轮次无法续接；确认工作区已落地改动后用 `rework ID --fresh --feedback '剩余工作'`。

</details>

---

### 先解卡点 · `BLOCKED`

- **大白话**：质检员说“卡住了（`BLOCKED`）”，意思是缺权限、环境坏了或者需求自相矛盾，现在没法判通过。这时候别硬往下走，先搞清楚卡在哪再继续。
- **新手只要记住**：
  - 绝对不要把“卡住了”当成“通过”直接合回。
  - 保留现场和记录，把卡点修好后再重跑对应的那一步。
- **命令入口**：主会话先排查卡点，拿不准就请用户拍板（三种运行方式相同）。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `review.verdict` | `BLOCKED` |
| `review.summary` / `findings` | 阻塞原因与建议 |
| `warnings` | 核对是否同时存在矛盾或证据缺失 |

**实现规则**

- 解除阻塞后重跑对应轮次或 `review`，再重新核对证据时效。

</details>

---

### 5. 最终拍板 · `status` / `diff` / `report` / `finalize`

- **大白话**：收尾前的最后一道眼睛把关：重新看一遍实际改了哪些文件、检查刚才的测试和质检证据是不是已经“过期”（比如测完之后又有人改了文件），然后由主会话做最终决定并留档。
- **新手只要记住**：
  - 一定要加 `--refresh`，不加的话看到的只是上次存下来的旧记忆。
  - 用 `dispatch finalize` 记录终审决定（接受 / 要求修改 / 阻塞）和补验证据；如果复核里某项标了 `UNVERIFIED`，实测通过后可以用 `--resolve N` 补齐。
  - 没开独立副本的任务，确认没问题后直接跳去「8. 正式结案」。
  - 质检结论只是给你参考——就算没拿到 `PASS`，最终合不合回也由你决定。
- **命令入口**：
  - 全托管（CLI）：
    `dispatch status ID --refresh && dispatch diff ID && dispatch report ID --refresh`
    `dispatch finalize ID --decision {accepted,changes_requested,blocked} --evidence TEXT [--evidence TEXT ...] [--resolve N ...] [--session SID]`
  - 半托管（混合）：用脚本看已有记录，同时由主会话把本机子会话的结果一起汇总。
  - 轻装（全原生）：主会话直接对比改动、测试结果和质检意见后向你汇报。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `evidence_summary.*.freshness` | `fresh` / `stale` / `unknown` / `not_checked` |
| `warnings` | `status` 将 `zero_tests`、`verify_output_incomplete`、`review_evidence_missing`、`verdict_inconsistency`、`verdict_advisory`、`freshness`、`review_artifact_*` 合并入 `warnings`（`report` 以顶部 WARNING 列出） |
| `totals` | `rounds` / `duration_sec` / `cost_usd` / `agent_rounds` / `models_used` |
| `diff` | 实时差异（`--stat` 仅输出 JSON 摘要）；单列的暂存区差异（index vs HEAD）需重点核对 |
| `finalize` 留痕 | 按轮次与工作区指纹保存 `decision`（`accepted` / `changes_requested` / `blocked`）、`evidence` 和 `--resolve N`（复核 `dod_checks` 从 1 开始的原始序号） |

**实现规则**

- `status` 与 `report` 默认只读已存状态；加 `--refresh` 才会重新扫描工作区，`status` 核对最新复核 JSON，`report` 逐轮核对。
- 遇到 `stale`、`unknown` 或 `review_artifact_*` 告警先排查、按需重跑；历史轮次告警会保留。
- `finalize` 不会自动结束会话编排，终审后仍需单独执行 `finish`；新轮次或现场变化后重新核对并终审。

</details>

---

### 6. 交付 · `apply` / `collect`

**非 Git 目录批量新建文档**时，按[分组起草与交付示例](references/advanced.md#非-git-文档并行交付)逐组验证和独立复核。先执行 `dispatch collect ID [ID ...] --dest DIR --dry-run` 核对清单，再把 `--dry-run` 换为 `--expect SHA256`，填入预演返回的 `manifest_sha256`。仅向已有目录新增文件，不覆盖同名条目。交付逐份完成，中途失败时核对 `delivered` 和现场。保留草稿直到确认交付。

**Git 工作树**使用下列回灌流程。

- **大白话**：如果你当初开了独立副本，这一步会把副本里做好的所有改动打包成一个完整补丁，一次性安全地贴回你的主项目。贴之前建议先“试演”一遍看看有没有冲突。
- **新手只要记住**：
  - 先跑 `--dry-run` 预演，查看 `workspace_conflict` 和 `warnings`。回灌时用 `--expect` 传入预演返回的 `preview_sha256`，写入前再核对补丁和源仓现场。
  - 真贴完后对比一下两个“指纹”（`patch_sha256` 和 `applied_patch_sha256`），一样就说明没走样。
  - 遇到敏感文件、补丁太大（>10 MiB）或跟主目录已有改动撞车，系统会死死拦住不让贴。
- **命令入口**：
  - 全托管（CLI）：`dispatch apply ID --dry-run` → `dispatch apply ID --expect SHA256` → 核对源仓后 `dispatch cleanup ID`。需要显式放行时，预演和实写传入相同的[放行开关](#手动放行开关与不可放行红线)。
  - 半托管（混合）/ 轻装（全原生）：跳过（改动本来就在原目录里，不用合回）。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `preview_sha256` | 绑定任务、源仓路径、补丁和源仓快照，传给 `--expect`；补丁为空或目标快照不完整时不返回 |
| `patch_sha256` / `applied_patch_sha256` | 预演摘要与实写摘要；回灌后比对两者 |
| `apply_state` | `pending` → `applying` → `applied` 或 `uncertain` |
| `warnings` | `out_of_scope_files`、`eol_conversion`、`source_head_drifted`、`source_dirty`、证据 `stale` / `unknown` 等 |
| `applied_overrides` | 显式放行留痕：`out_of_scope` / `incomplete_audit` / `readonly_edits` |

**实现规则**

- 可显式放行：`--allow-out-of-scope`、`--allow-incomplete-audit`（仅当前现场完整时）、`--allow-readonly-edits`。
- 当前现场观察不完整、预演不匹配或检查期间现场变化均不可放行，详见[安全闸门](#安全闸门什么情况会拦住你)。
- 出现 `eol_conversion` 时，即使补丁摘要一致，源仓文件字节也可能因换行符转换变化。

</details>

---

### 7. 清掉副本 · `cleanup`

- **大白话**：确认改动已经安全合回主目录后，把那个临时副本文件夹删掉省空间。如果副本里还有没交出去的新文件、被忽略的文件或者合回后又被改过，它会先拦住你防止误删。
- **新手只要记住**：
  - 不确定能不能删？先加 `--dry-run` 预演一遍，只读不删。
  - 合回后如果副本一点没动过、也没多出忽略文件，不用加 `--force` 就能干净删掉。
  - 被拦住时别急着强删！先看它列出来的文件清单，确认没用再考虑 `--force`。
  - 只要还有步骤卡在“进行中”，加 `--force` 甚至 `--purge` 都删不掉，要先去「卡死急救」。
- **命令入口**：
  - 全托管（CLI）：`dispatch cleanup ID [--dry-run | [--force] [--purge]]`
  - 批量清理：`dispatch cleanup --applied [--all-sessions] --dry-run` 先预演当前会话已结案、已合回的副本，加 `--all-sessions` 可跨会话。核对后去掉 `--dry-run`，只删除复检仍安全的副本，不会自动强删，也不能加 `--force` 或 `--purge`。
  - 半托管（混合）/ 轻装（全原生）：跳过（没开独立副本；想顺手删记录再加 `--purge`）。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `cleanable` / `would_remove_worktree` / `status` / `reason` | `--dry-run` 预演输出，用于判断能否普通清理及拒绝原因（与 `--force` / `--purge` 互斥） |
| `safe_cleanable` / `legacy_applied` / `needs_manual_review` | `--applied --dry-run` 分列可安全清理、缺少交付指纹的旧任务和需人工核对的副本 |
| `worktree.cleaned` | `state.json` 中的清理完成标记 |
| `worktree_removed` / `artifacts_purged` | 命令返回的实际清理布尔值 |
| `dirty_files` / `ignored_files` / `staged_divergent_files` | 相应检查返回的前 20 条明细；前两类另有 `dirty_file_count` / `ignored_file_count` |

**实现规则**

- `cleanup --dry-run` 对任务状态、工作树、真实 Git 索引和仓库对象库零写入，不删除工作树或记录。计算指纹时使用临时索引和临时对象目录。相比之下，`apply --dry-run` 虽不贴补丁，但 `build_worktree_patch` 用临时索引执行 `git add -A` 和 `git write-tree`，可能写入仓库对象库。
- 已交付且 `HEAD`、原始磁盘观察指纹、工作树指纹与索引 tree 均与 `applied` 一致，且无忽略文件、submodule、assume-unchanged / skip-worktree、clean filter 时可安全清理。
- `running` 轮次会连同 `--force` 与 `--purge` 一起硬拒绝；`apply_state` 为 `applying` / `uncertain` 属于默认拒绝，需人工核对现场后再决定是否 `--force`。

</details>

---

### 8. 正式结案 · `finish`

- **大白话**：告诉系统“这个活我彻底搞定啦”，把它从当前会话的待办看板里挪走。历史记录不会丢，以后随时能翻；而且只有结过案的任务，定期大扫除才会把它清掉。
- **新手只要记住**：
  - 彻底交付或决定不再管这个任务时，记得跑一下结案。
  - 要是还等着返工或等你拍板，就先别结案，留在看板里提醒自己。
  - 结案后万一又开新一轮干活，它会自动回到待办里。
- **命令入口**：
  - 全托管（CLI）/ 半托管（混合）：`dispatch finish ID [--session SID]`
  - 轻装（全原生）：跳过（本来就没有脚本任务记录）。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `session_finished_round` | 等于当前 `len(rounds)`；等于总轮次数时视为已结束编排 |
| `main_session_id` | 校验任务必须归属当前主会话（否则报错） |
| `finished` | 命令输出 `{"task_id", "main_session_id", "finished": true}` |

**实现规则**

- 任务锁忙或存在未完成 `running` 轮次时拒绝操作。
- 未 `finish` 的会话任务会被 `dispatch prune` 跳过并列在 `skipped_active_sessions` 中。

</details>

---

### 卡死急救 · `reconcile`

- **大白话**：万一中途电脑断电、关终端或者强杀了进程，任务就会永远僵在“进行中”，啥也不让你干。这个急救命令会先确认那个 AI 真的停掉了，再拍张照、把它解冻标记为“已中断”。
- **新手只要记住**：
  - 干活、返工、测试、质检任何一步强杀卡死，都能用这招解冻。
  - 如果它能自动确认子进程已经没了，直接跑就行；还活着的话可以先排查再加 `--terminate-child`。
  - 解冻后那一轮会被记成“审计不完整”，后面如果要合回主目录，先确认当前现场完整再考虑放行。
- **命令入口**：
  - 全托管（CLI）/ 半托管（混合）：`dispatch reconcile ID [--terminate-child] [--confirm-stopped]`
  - 轻装（全原生）：跳过（没有脚本的“进行中”记录，不会卡死在这里）。

<details>
<summary>底层字段与源码细节（给开发者看）</summary>

**关键字段**

| 字段 | 说明 |
| --- | --- |
| `reconciled` / `reconciled_rounds` / `terminated_child_pgid` | 恢复结果、处理的轮次号与已终止的进程组 |
| 自动条件 | 单条 `running`、任务锁空闲、`state` 与 `progress.json` 的 `child_seq` 严格匹配、`child_pgid` 已退出 |
| `--terminate-child` | `child_pgid` 仍存活时先排查；发送 `SIGTERM` 与升级 `SIGKILL` 前均校验 `child_lstart` |
| `--confirm-stopped` | 无法自动证明全部子进程已停时，确认工作区无残留写入进程后使用 |

**实现规则**

- `running` 轮次会同时阻塞新轮次、`attach` / `finish`、`apply` 与 `cleanup`（含 `--force` / `--purge`）。
- 无法证明子进程已停时不要清理现场；恢复后若要 `apply` 需当前现场观察完整并显式加 `--allow-incomplete-audit`。

</details>

---

## 每干一轮，后台偷偷帮你做哪 8 件事？

每次派人干活、返工、跑测试或质检，脚本都会按下面 8 步走一遍——关键是 **先锁门、先拍干前照，再记“进行中”**，这样就算半路断电也知道改过什么。

| 序号 | 步骤 | 对应源码动作 | 大白话说明 |
| --- | --- | --- | --- |
| 01 | 先查门锁 | `preflight · task_lock / cwd_lock` | 先看看任务是不是还卡在上一轮没结束、或者副本已经合回 / 删掉了。没问题就把门锁好，防止两个进程同时抢着改同一份文件。 |
| 02 | 干前拍照 · 记“进行中” | `pre_snapshot → status: "running"` | 拿锁之后 **先给工作区拍一张“干前照”**（记住每个文件的内容指纹和 Git 状态），然后才在账本里写上“进行中”。就算半路崩了也有对照物。 |
| 03 | 正式开工 | `Agent CLI / /bin/sh -c` | 把子进程信息记好，然后真正叫 AI 干活或者按顺序跑你的测试命令。干活默认每 30 秒写一次心跳报平安；输出日志单流最多留 50 MiB。 |
| 04 | 干完再拍照 | `observation.post_snapshot` | 不管这一轮是成功、失败、超时还是被 Ctrl+C 打断，收尾前都会再给工作区拍一张“干后照”，把现场老老实实记录下来。 |
| 05 | 对比抓异常 | `touched_files · unexpected_edits` | 把干前照和干后照叠在一起比：改了哪些文件？有没有超出允许范围？本来不准改的“只读环节”有没有偷改文件？连 Git 分支头变没变都能查出来。 |
| 06 | 定性打分 | `status · outcome · schema_valid` | 给这一轮盖个章：`status` 共有 5 种独立状态（`running` / `completed` / `failed` / `timeout` / `interrupted`，注意 `timeout` 是独立状态不是 `failed` 的一种）。跑测试看真退出码；质检核对 JSON 格式（只格式错时退出码是 `2`）。 |
| 07 | 查漏防糊弄 | `zero_tests · verdict_inconsistency` | 专门帮你抓“看起来通过其实有猫腻”的情况：比如测试跑了 0 个用例、质检口头说通过却列了个严重 Bug、测试完文件又被改过等，并把合法质检报告算好防篡改指纹存起来。 |
| 08 | 存档解锁 | `finished_at · duration_sec` | 写上结束时间和耗时，存好账本、把进度标成“已结束”，最后把门锁打开。就算这一轮干砸了，前面拍的照片和日志也全都会留着供你查。 |

---

## 安全闸门：什么情况会拦住你？

合回主目录（`apply`）和清掉副本（`cleanup`）之前，系统会自动把关。规则与真实脚本保持一致，最终决定永远由你拍板。

### 触发条件判定表

| 遇到了什么情况 | 对应原因码 | `apply`（合回主目录） | `cleanup`（清掉副本） |
| --- | --- | --- | --- |
| 改到了允许范围之外的文件 | `out_of_scope_files` / `worker_out_of_scope_files` | 默认拦住；确认需要可加 `--allow-out-of-scope` | 不拦 |
| 之前只读的质检 / 验证环节误改了文件 | `unexpected_edits` / `readonly_unexpected_edits` | 默认拦住；确认处理好可加 `--allow-readonly-edits` | 不拦 |
| 之前有轮次的记录不完整（比如曾经卡死过） | `audit_complete=false` / `audit_incomplete` | 默认拦住；**仅当下现场完整时** 可加 `--allow-incomplete-audit` | 不拦 |
| 现在工作区没扫全，连当下状态都说不准 | `audit_incomplete`（`live_observation_complete=false`） | **直接拦住**（不可放行） | 另查交付指纹 |
| 检查中工作树或源仓变化 | `worktree_changed_during_apply` / `target_changed_during_check` | 停止，核对现场后重新预演 | 保留未交付改动 |
| `--expect` 与当前补丁或源仓快照不符 | `preview_mismatch` | 停止，重新核对预演结果 | 保留未交付改动 |
| Git 实写补丁失败 | `patch_apply_failed` | 标记 `apply_state=uncertain`，不可直接重试 | 默认拦住，保留现场 |
| 补丁要改的文件，主目录里也正改到一半 | `dirty_overlap` | **直接拦住**（不可放行） | 不拦 |
| 带了密钥等敏感文件、补丁超 10 MiB 或贴不上去 | `sensitive_files_in_patch` / `patch_too_large` / `patch_check_failed` | **直接拦住**（不可放行） | 不拦 |
| 还有一轮卡在“进行中”没收尾 | `running_round_active` | **直接拦住**（不可放行） | **死死拦住**（`--force` / `--purge` 都没用） |
| 上次合回卡在半路，结果不确定 | `apply_state=applying\|uncertain` / `apply_state_blocked` | **直接拦住**（不可放行） | 默认拦住（文本报错保现场，核对后再 `--force`） |
| 证据过期了，或者测试跑了 0 个用例 | `freshness: stale\|unknown` / `zero_tests` | 仅提醒，不拦 | 不拦 |
| 副本里还有没交的改动或被忽略的文件 | `dirty_files` / `ignored_files`（清理明细） | 另查补丁和现场 | 默认拦住并列出清单（备份确认不要后再 `--force`） |

### 手动放行开关与不可放行红线

- **可显式放行（仅对 `apply` 生效，放行会记入 `applied_overrides` 与 `warnings`）**：
  - `--allow-out-of-scope`：逐项确认越界修改确实有授权。
  - `--allow-incomplete-audit`：仅当无 `running` 轮次且当下现场观察完整（`coverage=full`、`hash_skipped=false` 且能计算观察摘要）时生效。
  - `--allow-readonly-edits`：确认历史只读误改已处置且当前差异符合预期。
- **不可放行红线（`apply` 一律拦截）**：
  - `apply_state_blocked`、`running_round_active`、`audit_incomplete`（`live_observation_complete=false`）、`dirty_overlap`、`sensitive_files_in_patch`、`patch_too_large`（>10 MiB）、`patch_check_failed`。
  - `worktree_changed_during_apply`、`target_changed_during_check`、`preview_mismatch`：检查差异后重新预演；`patch_apply_failed`：先人工核对源仓和工作树，不要重复应用。
  - 补丁漏了净改动（`patch_missing_paths`）、出现未观测路径（`unobserved_patch_paths`）、有改动却打出空补丁（`patch_empty_despite_changes`）、读取空白符配置失败（`whitespace_config_failed`）。
- **关于 `cleanup`**：
  - `running` 轮次即使加 `--force` 与 `--purge` 也会被拒绝。
  - `cleanup ID` 被拦住时返回 `error` 文本说明（不是 `apply_state_blocked` 原因码）。
  - 没开独立副本时无需 `apply`；`cleanup --purge` 仅在确认无卡死轮次时顺手删掉记录和锁。

### 常见卡住场景速查表

| 场景 | `apply` 结论 | `cleanup` 结论 | 建议下一步命令 |
| --- | --- | --- | --- |
| 一切正常 | 核对预演后实写 | 核对交付后清理 | `dispatch apply ID --dry-run` → `dispatch apply ID --expect SHA256` → `dispatch cleanup ID` |
| 改超了范围 | 先拦住，核对后可手动放行 | 未交付改动不能直接清理 | `dispatch apply ID --dry-run --allow-out-of-scope` |
| 之前有轮次没审全 | 先拦住，当下完整可放行 | 未交付改动不能直接清理 | `dispatch apply ID --dry-run --allow-incomplete-audit` |
| 程序强杀卡死了 | 直接拦住，不能合回 | 死死拦住，强删也没用 | `dispatch reconcile ID`（先解冻） |
| 上次合回半路失败 | 直接拦住，不能合回 | 默认拦住，保现场 | 先核对源仓和副本，勿重复贴补丁；确认不要后再 `dispatch cleanup ID --force` |
| 副本还有未交改动 | 可以直接合回（视其他条件） | 默认拦住，列出清单 | `dispatch cleanup ID --dry-run` 查看清单；备份确认不要后再 `dispatch cleanup ID --force` |

---

## 平时还会用到的 12 个小工具

加上上面流程图里的 15 个子命令（`doctor`、`init`、`work`、`verify`、`review`、`rework`、`status`、`diff`、`report`、`finalize`、`apply`、`collect`、`cleanup`、`finish`、`reconcile`），共 **27 个子命令**。

| 小工具 | 命令 | 作用 | 常用参数 |
| --- | --- | --- | --- |
| **看任务清单** | `dispatch list` | 一眼列出记过的任务和最新进度，也能只筛出还没删掉的副本。 | `[--active-worktrees] [--current-session \| --session SID] [--include-finished]` |
| **看实时进度大盘** | `dispatch board` | 像看板一样盯住正在跑的任务，加 `--watch` 每 2 秒自动刷新。 | `[--current-session \| --session SID \| --all \| --terminal TTY PID] [--include-finished]`；文本用 `--details`、`--watch`，JSON 用 `--json [--log TASK_ID]`，按终端查询须用 JSON |
| **更新计划** | `dispatch plan` | 替换任务的完整步骤，至少一步，参数可重复。 | `ID [--done STEP] [--doing STEP] [--next STEP] [--session SID]` |
| **登记原生任务** | `dispatch native` | 供面板和 JSON 看板显示；首次须用 `running` 并给出标题。 | `ID --status STATUS [--title TEXT] [--agent NAME] [--cwd DIR] [--session SID]` |
| **关联分屏** | `dispatch bind` | 将会话关联到当前或指定终端。 | `[--session SID] [--terminal TTY PID]` |
| **接收宿主事件** | `dispatch panel-hook` | 自动关联会话或登记原生子任务。 | 从标准输入读取事件 JSON |
| **看轮次日志** | `dispatch logs` | 只读查看日志末尾的活动，默认取最新一轮的最后 20 条。`--raw` 改看原始行，仍限长并尽力脱敏。 | `ID [--round N] [--tail N] [--raw]` |
| **记录业务核验** | `dispatch note` | 按轮次和检查项追加实测结果、来源与证据，支持更正和撤回。 | `ID --source main_session --subject CHECK --result confirmed --summary TEXT --evidence TEXT` |
| **看使用统计** | `dispatch stats` | 汇总近 N 个自然日（默认 7 天）创建的任务、完成率、完整流程双通过率和跨日期的已合回未清理副本。`--cwd DIR` 按项目筛选，`--text` 将 JSON 换成紧凑文本。 | `[--days N] [--cwd DIR] [--text] [--current-session \| --session SID]` |
| **接手旧任务** | `dispatch attach` | 把以前或别的窗口的任务挪到当前会话继续管；正在跑的时候不让挪。 | `ID [--session SID]` |
| **不打扰地偷看进度** | `dispatch resume` | 只读查看交接摘要，不会扫描文件也不会开工；锁忙时也能看心跳。 | `ID` |
| **定期大扫除** | `dispatch prune` | 默认清理当前会话 7 天前已结案的记录；无标识时只清理无归属记录。`--all-sessions` 跨会话清理已结案任务，配合 `--include-unassigned` 可纳入未结案的过期无归属任务。过期原生终态记录另计 `pruned_native_count`。保留运行中任务和活跃工作树。 | `[--older-than-days N] [--dry-run] [--all-sessions [--include-unassigned]] [--session SID]` |

---

## 支持的 Agent 策略与项目结构

### 默认权限策略

| Agent | Worker | Reviewer |
| --- | --- | --- |
| `claude` | 默认读取项目与用户配置；缺失或为 `default`、`manual`、`plan` 时用 `acceptEdits` | `plan`，加 `--safe-mode` 和 `--tools Read,Glob,Grep`，并禁用常见编辑工具；CLI 尽力限制为只读，不是操作系统沙箱 |
| `codex` | `--no-daemon`，`workspace-write`，不请求审批 | `--no-daemon`，`read-only`，不请求审批 |
| `agy` | `--no-server`，默认 `auto` | `--no-server`，`plan` 并启用 CLI 沙箱 |
| `pi` | 沿用 Pi 的工具和信任配置 | 仅开放 `read,grep,find,ls`，禁用扩展、MCP 和受信任设置控制的项目资源 |
| `opencode`（OpenCode v2） | 沿用配置，交互审批请求自动拒绝 | 通过独立的 `agent-dispatch-review` 角色仅开放 `read,glob,grep` |

> [!NOTE]
> 完整参数（模型、推理强度、权限模式、范围 glob、主会话归组、环境变量与日志脱敏）见 [references/advanced.md](references/advanced.md)。进度默认写入 stderr，设 `AGENT_DISPATCH_PROGRESS=0` 关闭；心跳默认 `AGENT_DISPATCH_HEARTBEAT_SEC=30`。

### 项目结构

- [SKILL.md](SKILL.md)：主会话编排规范与最小闭环指南。
- [references/advanced.md](references/advanced.md)：原生 / 混合派发、完整参数、权限策略、Git 压测隔离、回灌与清理细节。
- [resources/review-schema.json](resources/review-schema.json)：Reviewer 验收 JSON Schema。
- [scripts/dispatch.py](scripts/dispatch.py)：CLI 入口（核心实现位于 `scripts/dispatch_lib/`）。
- `tests/`：单元测试套件。

运行全部单元测试：

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests
```

- 运行单个测试文件：`python3 -m unittest tests/test_xxx.py`。
- 在 macOS 上单独运行 Swift 面板测试：`python3 -m unittest tests/test_macos_panel.py`。
