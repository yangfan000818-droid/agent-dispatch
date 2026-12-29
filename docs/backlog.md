# 问题记录与待办

## 待修复（暂无）

## 已修复

### P1 · Codex 后台派发后，Ghostty 面板仍提示「当前分屏未关联会话」

2026-12-29 在 `5058f5d` 复现。使用 GSToolbar 的「跟随当前会话」模式时，用户已派发任务，面板仍提示在该分屏派发任务。重复派发也会遇到相同的关联失败。

#### 复现与定位

1. 在同一项目打开两个 Ghostty 分屏，各运行一个 Codex 会话。由无控制终端的 Codex 后台服务执行其中一个会话的 `init` 和 `plan`。
2. 用 GSToolbar 内置脚本查询 `board --json --current-session --include-finished`。本次可查到已结案的 AGY 审核及三个步骤。
3. 用同一脚本查询 `board --json --terminal TTY PID --include-finished`，传入未关联分屏的设备名和前台进程号。返回 `session_id: null` 和空任务列表。用临时状态目录复测，显式绑定后能读到已结案任务及步骤。

[`init` 和 `plan`](../scripts/dispatch_lib/lifecycle.py) 保存任务后调用 [`terminal.register()`](../scripts/dispatch_lib/terminal.py)。本次脚本的父进程是由 `launchd` 托管的 Codex 后台服务。`_host()` 沿父进程链找不到前台终端，脚本静默跳过登记。面板[按终端查找会话](../scripts/dispatch_lib/board.py)时因此得到空结果。

现场两个前台 Codex 进程使用同一项目目录。工具进程继承的 `GHOSTTY_SURFACE_ID` 与后台服务相同，和两个前台进程的值均不同。仅凭目录、继承的环境变量或查询时的焦点分屏推断来源，可能误绑另一个会话。

#### 修复与验收

后台派发通过 [Codex 本地索引和 Ghostty 分屏元数据](../scripts/dispatch_lib/codex_terminal.py) 核对会话名称、工作目录和前台进程。写入前重新检查分屏 ID、终端设备、进程号和启动时间。匹配仅用于面板展示。

- [x] 本次派发自动关联了当前分屏，已安装的 GSToolbar 内置脚本可查到修复任务和已结案的 AGY 审核。另一分屏保持原有关联。
- [x] 使用两个真实分屏和临时任务、临时索引交替更新计划并结案，分别用 GSToolbar 内置脚本查询，两个分屏都只返回各自的任务和步骤。
- [x] [终端测试](../tests/test_terminal.py) 覆盖无控制终端、陈旧的分屏标识、重名、进程复用、分屏切换及手动关联冲突。

自动关联失败时，命令提示任务已保存。在目标分屏打开「全部任务」，展开任务后点「关联到当前分屏」。
