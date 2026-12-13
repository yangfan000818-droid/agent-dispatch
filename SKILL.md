---
name: agent-dispatch
description: >-
  主会话将编码、文档、调研、审计或迁移任务派发给外部 claude、codex、agy 或 pi，
  直接运行验证命令，安排独立只读复核并终审交付。适用于用户要求跨 CLI 协作、
  独立 Git 工作树或文件范围审计的任务。被派发的子任务不得使用。
---

# Agent Dispatch

**仅主规划会话使用。** 如果你是被派发的 Worker / Reviewer，或 `AGENT_DISPATCH_DEPTH` 已设置且非零或无效，不得激活本技能或调用脚本。简单问答、小修直接完成；同类模型并行任务优先用宿主子 Agent。

主会话负责定义目标、权限边界、验收标准和最终决策。Worker 和 Reviewer 默认都用 `claude`（Claude Code），也可分别改用 `codex`、`agy` 或 `pi`。用户指定两者都用 Pi 时，在 `init` 加 `--worker pi --reviewer pi`。通常不覆盖模型与推理强度。完整参数见 [进阶参考](references/advanced.md)。

## 1. 选工作目录，明确验收标准

只在可信项目和配置中运行。默认原地工作，注意保护已有未提交改动；并行写任务各自用 `--worktree`，从指定提交创建独立的 **detached HEAD** 工作树，不复制本地未提交文件或忽略的依赖。`--scope` 只做事后审计，工作树也不是安全沙箱。

任务状态、日志和工作树共用 `~/.cache/agent-dispatch`。有未交付文件时不能当作可丢弃缓存。建议立项前用 `AGENT_DISPATCH_HOME` 指向项目外的私有持久目录，后续命令保持一致。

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

记录返回的 `task_id`。`--kind` 可选 `general`（默认，含迁移）、`code`、`docs`、`research`。文档或调研应写明交付位置、参考来源和事实核查标准。非 Git 目录只能原地工作；复核依据变更清单和最终内容，不能还原修改前文本或已删除内容。

## 2. 执行、验证、独立复核

```sh
id='替换为返回的 task_id'
dispatch work "$id"
dispatch verify "$id" --readonly --cmd 'PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_parser'
dispatch review "$id" --focus '核对空输入与已有合法输入的兼容性'
```

逐轮检查结果再继续。需另派人写测试时，可在验证前运行 `dispatch work "$id" --agent agy --extra '只补充解析测试，不改实现'`。这是第二轮 Worker，`--extra` 只追加提示，不提供独立测试权限或更窄的文件范围。

- `verify` 可选，由脚本直接执行主会话审核过的 shell 命令，记录真实退出码。Reviewer 使用 CLI 尽力只读策略；它和 `verify --readonly` 都通过前后快照查找意外修改，不提供操作系统级隔离。
- 先看 `status`、`error_kind`、`exit_code`。执行失败时不采信结论。再看 `warnings`、`observation` 和命令结果；复核还需 `schema_valid=true`，并逐项检查 [验收 JSON](resources/review-schema.json) 中的证据。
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

`status` / `report` 默认只读已存状态，`last_observed_at` 是上次观察时间，`freshness=not_checked` 不代表验证仍有效。终审用 `--refresh` 比较现场，分别检查最新验证和复核是否 `fresh`；`stale` 或 `unknown` 时先排查、按需重跑。`diff` 总是读取现场。

原地任务无需回灌。工作树任务先审阅实际差异、范围、只读异常和验收证据。**验证与复核结论仅供决策，`apply` 不强制通过。**

```sh
dispatch apply "$id" --dry-run
dispatch apply "$id"
```

回到源仓核对交付结果，再单独运行 `dispatch cleanup "$id"`。若拒绝清理，先保留现场并检查未交付改动。向用户说明实际变更、验证结果、复核与返工情况、交付位置及残余风险。
