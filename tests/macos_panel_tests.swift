import Darwin
import Foundation

private struct Failure: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}

private func check(_ ok: Bool, _ message: String, line: Int = #line) throws {
    if !ok { throw Failure("line \(line): \(message)") }
}

@MainActor
private func eventually(_ message: String, _ condition: () async -> Bool) async throws {
    let deadline = ContinuousClock.now + .seconds(5)
    while !(await condition()) {
        if ContinuousClock.now >= deadline { throw Failure(message) }
        try await Task.sleep(for: .milliseconds(10))
    }
}

private let pane = Pane(id: "one", tty: "/dev/ttys001", pid: "42")

// Exercise the private ProcessSession through the same entry point used by the panel.
private func python(_ code: String, _ arguments: [String] = [], timeout: TimeInterval = 5,
                    reap: Bool = false) async throws -> Data {
    try await DispatchCLI.run([code] + arguments, scriptPath: "-c", timeout: timeout, waitForReapOnCancel: reap)
}

private let sleeper = """
import os, signal, sys, time
if sys.argv[2] == 'ignore':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1], 'w') as f:
    f.write(str(os.getpid()))
time.sleep(12)
"""

private func pid(_ file: String) -> pid_t? {
    guard let text = try? String(contentsOfFile: file, encoding: .utf8), let value = pid_t(text), value > 1
    else { return nil }
    return value
}

private func gone(_ child: pid_t) -> Bool {
    kill(child, 0) == -1 && errno == ESRCH
}

@MainActor
private func testProcesses() async throws {
    // This task cannot enter the main actor before cancel() below.
    let beforeLaunch = Task { @MainActor in try await python(sleeper, ["prelaunch", "normal"]) }
    beforeLaunch.cancel()
    do {
        _ = try await beforeLaunch.value
        throw Failure("pre-cancelled launch succeeded")
    } catch is CancellationError {}
    try check(!FileManager.default.fileExists(atPath: "prelaunch"), "pre-cancelled child started")

    // A fast exit may be delivered while Process.run() is still returning.
    for _ in 0..<20 {
        let data = try await DispatchCLI.run([], executableURL: URL(fileURLWithPath: "/usr/bin/true"),
                                             scriptPath: "unused")
        try check(data.isEmpty, "unexpected output from true")
    }
    let immediate = try await python("print('done')")
    try check(immediate == Data("done\n".utf8), "lost stdout on immediate exit")
    do {
        _ = try await python("import time; time.sleep(3)", timeout: 0.000001, reap: true)
        throw Failure("launch-time timeout succeeded")
    } catch PanelError.board {}

    let running = Task { try await python(sleeper, ["running", "normal"]) }
    try await eventually("child never started") { pid("running") != nil }
    guard let child = pid("running") else { throw Failure("missing child PID") }
    running.cancel()
    do {
        _ = try await running.value
        throw Failure("running query ignored cancellation")
    } catch is CancellationError {}
    try await eventually("cancelled child survived") { gone(child) }

    do {
        _ = try await python(sleeper, ["timeout", "ignore"], timeout: 1.5)
        throw Failure("timeout succeeded")
    } catch PanelError.board {}
    guard let stubborn = pid("timeout") else { throw Failure("timeout before SIGTERM handler installed") }
    try await eventually("SIGTERM-ignoring child was not killed") { gone(stubborn) }

    // The direct child exits, but stdout cannot reach EOF until the descendant exits.
    let output = try await python("""
    import os, time
    child = os.fork()
    if child == 0:
        end = time.monotonic() + 8
        while time.monotonic() < end and not os.path.exists('release'):
            time.sleep(.02)
        os._exit(0)
    with open('descendant', 'w') as f:
        f.write(str(child))
    os.write(1, b'ready')
    """, timeout: 3)
    guard let descendant = pid("descendant") else { throw Failure("missing descendant PID") }
    try check(output == Data("ready".utf8), "lost inherited-pipe output: \(output as NSData)")
    try check(!gone(descendant), "waited for descendant EOF instead of draining stdout")
    try Data().write(to: URL(fileURLWithPath: "release"))
    try await eventually("descendant did not exit") { gone(descendant) }
}

private actor BindRunner {
    private(set) var calls: [String] = []
    private(set) var overlap = false
    private var released = false

    func release() { released = true }

    func run(_ args: [String]) async throws -> Data {
        guard args.count == 6, args == ["bind", "--session", args[2]] + pane.arguments else {
            throw Failure("unexpected bind arguments: \(args)")
        }
        let id = args[2]
        calls.append(id)
        if id == "stubborn" {
            return try await python(sleeper, ["bind-pid", "ignore"], reap: true)
        }
        if let old = pid("bind-pid"), !gone(old) { overlap = true }
        if id == "broken" {
            while !released { try await Task.sleep(for: .milliseconds(10)) }
            throw PanelError.binding
        }
        return Data()
    }
}

// Signal from the isolated task so the caller resumes only after bind has reached its first suspension.
private extension GhosttySession {
    func enqueue(_ id: String) async -> Task<Void, Error> {
        var pending: Task<Void, Error>!
        await withCheckedContinuation { (started: CheckedContinuation<Void, Never>) in
            pending = Task {
                started.resume()
                try await self.bind(id, to: pane)
            }
        }
        return pending
    }
}

@MainActor
private func testBindings(_ data: Data) async throws {
    let runner = BindRunner()
    let ghostty = GhosttySession(paneProvider: { pane }, cliRunner: { try await runner.run($0) })
    let store = PanelStore(ghostty: ghostty, cliRunner: { _ in data })
    defer { store.stop() }
    store.start()
    store.bind("stubborn")
    try await eventually("bind never started") { pid("bind-pid") != nil }
    store.stop()
    store.start()
    store.bind("reopened")
    try await eventually("reopened bind did not finish") { !store.loading && !store.board.tasks.isEmpty }
    try check(store.bindingError == nil, "cancelled bind poisoned new presentation")
    try check(await !runner.overlap, "new bind started before the previous process was reaped")

    let failing = await ghostty.enqueue("broken")
    try await eventually("failed bind never entered runner") { await runner.calls.last == "broken" }
    let cancelled = await ghostty.enqueue("cancelled")
    let next = await ghostty.enqueue("next")
    let last = await ghostty.enqueue("last")
    cancelled.cancel()
    try check(await runner.calls == ["stubborn", "reopened", "broken"], "queued bind bypassed FIFO")
    await runner.release()
    do {
        try await failing.value
        throw Failure("bind error was swallowed")
    } catch PanelError.binding {}
    do {
        try await cancelled.value
        throw Failure("queued bind ignored cancellation")
    } catch is CancellationError {}
    try await next.value
    try await last.value
    try check(await runner.calls == ["stubborn", "reopened", "broken", "next", "last"], "wrong bind order")
}

private actor Focus {
    private var current: Pane?
    private(set) var lastQuery: [String] = []
    func record(_ args: [String]) { lastQuery = args }
    func set(_ value: Pane) { current = value }
    func read() throws -> Pane {
        guard let current else { throw PanelError.permission }
        return current
    }
}

@MainActor
private func testStore(_ data: Data) async throws {
    let focus = Focus()
    let ghostty = GhosttySession(paneProvider: { try await focus.read() }, cliRunner: { _ in throw PanelError.binding })
    let store = PanelStore(ghostty: ghostty, cliRunner: { args in
        await focus.record(args)
        return data
    })
    defer { store.stop() }
    var changes = 0
    store.onPaneChange = { [weak store] in
        changes += 1
        store?.stop()
    }
    store.start()
    try await eventually("missing automation denial") { store.problem == .permission && !store.loading }
    store.select(.all)
    try await eventually("all tasks did not load after denial") { store.board.tasks.count == 2 }
    try check(await focus.lastQuery == ["board", "--json", "--all"], "missing all-tasks query")
    await focus.set(pane)
    store.select(.follow)
    try await eventually("follow did not retry automation") { !store.loading && store.board.tasks.count == 2 }
    try check(store.problem == nil && store.scope == .follow, "follow retained permission failure")
    try check(await focus.lastQuery == ["board", "--json"] + pane.arguments + ["--include-finished"],
              "follow did not query the focused terminal")

    store.select(.pinned("panel-tests"))
    try await eventually("pin failed") { !store.loading && store.board.sessionId == "panel-tests" }
    store.search = "old"
    store.toggle("panel-task", expandedByDefault: false)
    store.bind("bad")
    try await eventually("bind failure not shown") { store.bindingError == .binding }
    store.stop()
    try check(store.board == .empty && store.expansion.isEmpty && store.search.isEmpty && !store.loading
              && store.problem == nil && store.bindingError == nil, "presentation state survived close")
    await focus.set(Pane(id: "two", tty: "/dev/ttys002", pid: "54"))
    store.start()
    try await eventually("reopen kept stale opening pane") { store.board.tasks.count == 2 }
    try check(store.scope == .pinned("panel-tests") && changes == 0, "reopen discarded pinned session")
    try check(await focus.lastQuery == ["board", "--json", "--session", "panel-tests", "--include-finished"],
              "reopen did not query the pinned session")
    await focus.set(pane)
    store.refresh(force: true)
    try await eventually("pinned pane switch did not close panel") { changes == 1 }
    try check(store.board == .empty, "pane change retained stale tasks")
}

private actor MockBoard {
    private var data: Data
    init(_ data: Data) { self.data = data }
    func set(_ next: Data) { data = next }
    func read() -> Data { data }
}

@MainActor
private func testHistoryExpansion(_ data: Data, _ reworkData: Data) async throws {
    let focus = Focus()
    await focus.set(pane)
    let mockBoard = MockBoard(reworkData)
    let ghostty = GhosttySession(paneProvider: { try await focus.read() }, cliRunner: { _ in throw PanelError.binding })
    let store = PanelStore(ghostty: ghostty, cliRunner: { _ in await mockBoard.read() })
    defer { store.stop() }
    store.start()
    try await eventually("rework board did not load") { store.board.tasks.contains { $0.id == "rework-task" } }
    store.toggleHistory("rework-task")
    store.toggleHistory("missing-task")
    try check(store.expandedHistory == ["rework-task", "missing-task"], "toggleHistory did not insert IDs")

    // Refresh in same session with changed snapshot retains existing IDs and drops missing ones.
    await mockBoard.set(Data(String(decoding: reworkData, as: UTF8.self)
        .replacingOccurrences(of: "\"panel-task\"", with: "\"panel-task-2\"").utf8))
    store.refresh(force: true)
    try await eventually("stale history ID not pruned") { store.expandedHistory == ["rework-task"] }
    store.toggleHistory("rework-task")
    try check(store.expandedHistory.isEmpty, "toggleHistory did not remove ID")
    store.toggleHistory("rework-task")

    // Scope change clears expandedHistory.
    store.select(.all)
    try check(store.expandedHistory.isEmpty, "select(.all) retained expandedHistory")

    // stop() clears live expandedHistory, and reopening the same session restores it from memory.
    store.toggleHistory("rework-task")
    store.stop()
    try check(store.expandedHistory.isEmpty, "stop() retained expandedHistory")
    store.start()
    try await eventually("reopen did not restore remembered history") {
        store.expandedHistory == ["rework-task"]
    }
    store.stop()
    try check(store.expandedHistory.isEmpty, "second stop() retained expandedHistory")

    // Cross-session update clears expandedHistory when sessionId changes.
    let otherData = Data("""
    {"session_id": "other", "tasks": []}
    """.utf8)
    let switcherBoard = MockBoard(reworkData)
    let switcher = PanelStore(ghostty: ghostty, cliRunner: { _ in await switcherBoard.read() })
    defer { switcher.stop() }
    switcher.select(.all)
    try await eventually("switcher initial load failed") { !switcher.loading }
    switcher.toggleHistory("rework-task")
    await switcherBoard.set(otherData)
    switcher.select(.pinned("other"))
    try await eventually("switcher other session load failed") { switcher.board.sessionId == "other" }
    try check(switcher.expandedHistory.isEmpty, "session change retained expandedHistory")
    _ = data
}

private func testDecode(_ data: Data, _ reworkData: Data) throws {
    let all = try Query.all.decode(Data("""
    {"session_id": null, "tasks": [
        {"task_id": "open", "title": "Review", "project": "project", "source_cwd": "/project",
         "group": "attention", "status": "证据不足", "step": "复核", "age": "1秒前",
         "finished": false, "attention_reason": "R2 review UNVERIFIED"},
        {"task_id": "native:done", "title": "Helper", "project": "project", "source_cwd": "/project",
         "group": "passed", "status": "已完成", "step": "原生", "age": "2秒前", "finished": true}
    ]}
    """.utf8))
    try check(all.tasks.map(\.finished) == [false, true], "lost completion flags in all tasks")
    try check(all.tasks.map(\.attentionReason) == ["R2 review UNVERIFIED", nil], "wrong attention reasons")

    let board = try Query.session("panel-tests").decode(data)
    try check(board.sessionId == "panel-tests" && board.tasks.count == 2, "wrong session or task count")
    let task = board.tasks.first { $0.id == "panel-task" }
    try check(task?.manualNote.map(BoardText.manualNoteSummary) == "主会话核验 · 执行前 · 已确认 1",
              "lost zero-round verification from CLI")
    try check(task?.plan == [PlanStep(title: "Inspect", status: .completed),
                             PlanStep(title: "Test", status: .inProgress),
                             PlanStep(title: "Deliver", status: .pending)], "lost CLI plan or step ordering")
    let native = board.tasks.first { $0.id == "native:helper" }
    try check(native?.repository == "project" && native?.title == "Helper", "lost native row")
    try check(try Query.terminal(pane).decode(data) == board, "terminal query changed snapshot")
    do {
        _ = try Query.session("other").decode(data)
        throw Failure("accepted a different session")
    } catch PanelError.board {}

    // Real CLI rework fixture decodes ReworkInfo, round, and enriched fallback PlanStep metadata.
    let reworkBoard = try Query.session("panel-tests").decode(reworkData)
    guard let rw = reworkBoard.tasks.first(where: { $0.id == "rework-task" }) else {
        throw Failure("missing rework-task in rework fixture")
    }
    try check(rw.round == 4, "wrong rework task round: \(String(describing: rw.round))")
    try check(rw.rework == ReworkInfo(count: 1, phase: .history, agent: "Claude", round: 3,
                                      triggerRound: 2, triggerReason: "review_changes_requested",
                                      resumedFromRound: 1),
              "unexpected ReworkInfo: \(String(describing: rw.rework))")
    try check(rw.plan?.count == 4, "wrong rework plan count")
    try check(rw.plan?[1] == PlanStep(title: "复核 · OpenCode", status: .stopped, round: 2,
                                      role: "review", outcome: "REQUEST_CHANGES", superseded: true),
              "unexpected superseded step: \(String(describing: rw.plan?[1]))")
    try check(rw.plan?[2] == PlanStep(title: "返工 · Claude", status: .completed, round: 3,
                                      role: "rework", reworkIndex: 1,
                                      triggerRound: 2, triggerReason: "review_changes_requested",
                                      resumedFromRound: 1),
              "unexpected rework step: \(String(describing: rw.plan?[2]))")

    // Unknown rework phase and unknown PlanStep.Status fall back safely to .unknown.
    let unknownPhase = try Query.all.decode(Data("""
    {"session_id": null, "tasks": [
        {"task_id": "future", "title": "Future", "project": "p", "source_cwd": "/p",
         "group": "active", "status": "返工中", "step": "Claude / 返工", "age": "1秒前",
         "verify": "通过", "review": "-", "finalization": "-", "attention_round": 2,
         "running_sec": 45, "running_stage": "agent_running",
         "rework": {"count": 3, "phase": "some_future_phase"},
         "plan": [{"title": "新步骤", "status": "future_status", "round_status": "timeout",
                   "duration_sec": 12, "commands_total": 3, "commands_passed": 2, "stalled": true}]}
    ]}
    """.utf8))
    let future = unknownPhase.tasks.first
    try check(future?.rework?.phase == .unknown, "unknown rework phase did not fall back")
    try check(future?.rework?.count == 3, "lost rework count on unknown phase")
    try check(future?.verify == "通过" && future?.attentionRound == 2
              && future?.runningSec == 45 && future?.runningStage == "agent_running",
              "lost new optional task metadata")
    try check(future?.plan?.first?.status == .unknown, "unknown PlanStep.Status did not fall back")
    try check(future?.plan?.first?.roundStatus == "timeout"
              && future?.plan?.first?.durationSec == 12
              && future?.plan?.first?.commandsTotal == 3
              && future?.plan?.first?.commandsPassed == 2
              && future?.plan?.first?.stalled == true,
              "lost new optional step metadata")

    // Stale open & finish eligibility rules.
    let now = Date(timeIntervalSince1970: 1_767_100_000)
    let iso = ISO8601DateFormatter()
    let oldStamp = iso.string(from: now.addingTimeInterval(-4 * 86400))
    let freshStamp = iso.string(from: now.addingTimeInterval(-2 * 86400))
    let decoded = try Query.session("s1").decode(Data("""
    {"session_id": "s1", "tasks": [
        {"task_id": "stale-rej", "main_session_id": "s1", "title": "Old", "project": "p", "source_cwd": "/p",
         "group": "attention", "status": "需修改", "step": "OpenCode / 复核", "age": "4天前",
         "updated_at": "\(oldStamp)", "finished": false, "attention_reason": "review_changes_requested"},
        {"task_id": "fresh-rej", "main_session_id": "s1", "title": "New", "project": "p", "source_cwd": "/p",
         "group": "attention", "status": "需修改", "step": "OpenCode / 复核", "age": "2天前",
         "updated_at": "\(freshStamp)", "finished": false, "attention_reason": "review_changes_requested"},
        {"task_id": "old-wt", "main_session_id": "s1", "title": "WT", "project": "p", "source_cwd": "/p",
         "group": "attention", "status": "需修改", "step": "OpenCode / 复核", "age": "4天前",
         "updated_at": "\(oldStamp)", "worktree_active": true, "finished": false,
         "attention_reason": "review_changes_requested"},
        {"task_id": "old-apply", "main_session_id": "s1", "title": "Apply", "project": "p", "source_cwd": "/p",
         "group": "attention", "status": "回灌待查", "step": "-", "age": "4天前",
         "updated_at": "\(oldStamp)", "finished": false, "attention_reason": "apply_state=uncertain"},
        {"task_id": "old-unexp", "main_session_id": "s1", "title": "RO", "project": "p", "source_cwd": "/p",
         "group": "attention", "status": "只读改动", "step": "-", "age": "4天前",
         "updated_at": "\(oldStamp)", "finished": false, "attention_reason": "R1 review unexpected_edits"},
        {"task_id": "old-stale-run", "main_session_id": "s1", "title": "Hung", "project": "p", "source_cwd": "/p",
         "group": "attention", "status": "久无心跳", "step": "-", "age": "4天前",
         "updated_at": "\(oldStamp)", "finished": false, "attention_reason": "heartbeat_stale"},
        {"task_id": "old-active", "main_session_id": "s1", "title": "Run", "project": "p", "source_cwd": "/p",
         "group": "active", "status": "执行中", "step": "-", "age": "4天前",
         "updated_at": "\(oldStamp)", "finished": false},
        {"task_id": "native:old", "main_session_id": "s1", "title": "Nat", "project": "p", "source_cwd": "/p",
         "group": "attention", "status": "久未更新", "step": "原生", "age": "4天前",
         "updated_at": "\(oldStamp)", "finished": false}
    ]}
    """.utf8))
    let byId = Dictionary(uniqueKeysWithValues: decoded.tasks.map { ($0.id, $0) })
    try check(byId["stale-rej"]?.isStaleOpen(now: now) == true, "4d rejected task should be stale")
    try check(byId["stale-rej"]?.canFinishFromPanel == true, "stale rejected task should be finishable")
    try check(byId["stale-rej"]?.isSafeBatchFinish == true, "stale rejected task should be batch-finishable")
    try check(byId["fresh-rej"]?.isStaleOpen(now: now) == false, "2d task should not be stale")
    try check(byId["old-wt"]?.isStaleOpen(now: now) == true, "old worktree task should be stale")
    try check(byId["old-wt"]?.canFinishFromPanel == true, "old worktree task should allow single finish")
    try check(byId["old-wt"]?.isSafeBatchFinish == false, "old worktree task must be excluded from batch finish")
    try check(byId["old-apply"]?.isStaleOpen(now: now) == false, "apply_state=uncertain must not fold")
    try check(byId["old-apply"]?.isSafeBatchFinish == false, "apply_state=uncertain must not batch finish")
    try check(byId["old-unexp"]?.isStaleOpen(now: now) == false, "unexpected_edits must not fold")
    try check(byId["old-stale-run"]?.isStaleOpen(now: now) == false, "heartbeat_stale must not fold")
    try check(byId["old-stale-run"]?.canFinishFromPanel == false, "heartbeat_stale must not finish")
    try check(byId["old-active"]?.isStaleOpen(now: now) == false, "active task must not fold")
    try check(byId["old-active"]?.canFinishFromPanel == false, "active task must not finish")
    try check(byId["native:old"]?.canFinishFromPanel == false, "native task must not finish")
}

private func testNewBoardSchema() throws {
    let now = Date(timeIntervalSince1970: 1_767_100_000)
    let iso = ISO8601DateFormatter()
    let oldStamp = iso.string(from: now.addingTimeInterval(-4 * 86400))
    let board = try Query.session("s1").decode(Data("""
    {"session_id": "s1", "tasks": [
        {"task_id": "limited", "main_session_id": "s1", "title": "Limited", "project": "p",
         "source_cwd": "/p", "group": "idle", "status": "已执行", "step": "Claude / 执行",
         "age": "1秒前", "finished": false, "is_running": false, "high_risk": false,
         "verify": "通过", "review": "-", "finalization": "-", "round": 1,
         "audit": {"level": "limited", "reasons": ["file_limit_exceeded"],
                   "affected_rounds": [1], "file_limit": 2000},
         "execution": {"worker_rounds": 1, "failed_rounds": [], "exit_code": 0},
         "plan": [{"title": "Inspect", "status": "completed"}, {"title": "Deliver", "status": "completed"}],
         "round_steps": [{"title": "执行 · Claude", "status": "completed", "round": 1, "role": "work",
                          "exit_code": 0, "audit_level": "limited"}]},
        {"task_id": "auto-mode", "main_session_id": "s1", "title": "mxxy", "project": "p",
         "source_cwd": "/p", "group": "attention", "status": "执行失败", "step": "Claude / 执行",
         "age": "1秒前", "finished": false, "is_running": false, "high_risk": true,
         "attention_reason": "auto_mode_unchecked", "attention_round": 1, "round": 1,
         "audit": {"level": "incomplete", "reasons": ["hash_unavailable"], "affected_rounds": [1]},
         "execution": {"worker_rounds": 1, "failed_rounds": [1], "exit_code": 1,
                       "diagnosis": {"kind": "auto_mode_unchecked", "blocked_tool_count": 4,
                                     "blocked_tools": {"Bash": 4}}},
         "round_steps": [{"title": "执行 · Claude", "status": "attention", "round": 1, "role": "work",
                          "outcome": "ERROR", "diagnosis_kind": "auto_mode_unchecked", "exit_code": 1,
                          "audit_level": "incomplete"}]},
        {"task_id": "running-risk", "main_session_id": "s1", "title": "RunningRisk", "project": "p",
         "source_cwd": "/p", "group": "attention", "status": "只读改动", "step": "Claude / 执行",
         "age": "4天前", "updated_at": "\(oldStamp)", "finished": false, "is_running": true,
         "high_risk": true, "attention_reason": "R1 work unexpected_edits", "attention_round": 1, "round": 1},
        {"task_id": "running-idle", "main_session_id": "s1", "title": "RunningIdle", "project": "p",
         "source_cwd": "/p", "group": "idle", "status": "已执行", "step": "Claude / 执行",
         "age": "4天前", "updated_at": "\(oldStamp)", "finished": false, "is_running": true, "high_risk": false},
        {"task_id": "high-idle", "main_session_id": "s1", "title": "HighIdle", "project": "p",
         "source_cwd": "/p", "group": "idle", "status": "已执行", "step": "Claude / 执行",
         "age": "4天前", "updated_at": "\(oldStamp)", "finished": false, "is_running": false, "high_risk": true},
        {"task_id": "future", "main_session_id": "s1", "title": "Future", "project": "p",
         "source_cwd": "/p", "group": "idle", "status": "已执行", "step": "-",
         "age": "1秒前", "finished": false, "is_running": false, "high_risk": false, "round": 2,
         "audit": {"level": "future_level", "reasons": ["future_reason", "unknown"],
                   "affected_rounds": []},
         "execution": {"worker_rounds": 2, "failed_rounds": [2],
                       "diagnosis": {"kind": "future_kind"}},
         "plan": [{"title": "Plan", "status": "completed"}],
         "round_steps": [{"title": "执行 · Claude", "status": "completed", "round": 1, "role": "work"},
                         {"title": "执行 · Claude", "status": "attention", "round": 2, "role": "work",
                          "diagnosis_kind": "future_kind", "exit_code": 2, "audit_level": "future_level"}]},
        {"task_id": "old-active", "main_session_id": "s1", "title": "OldActive", "project": "p",
         "source_cwd": "/p", "group": "active", "status": "执行中", "step": "-",
         "age": "4天前", "updated_at": "\(oldStamp)", "finished": false},
        {"task_id": "old-unexp", "main_session_id": "s1", "title": "OldUnexp", "project": "p",
         "source_cwd": "/p", "group": "attention", "status": "只读改动", "step": "-",
         "age": "4天前", "updated_at": "\(oldStamp)", "finished": false,
         "attention_reason": "R1 review unexpected_edits"}
    ]}
    """.utf8))
    let byId = Dictionary(uniqueKeysWithValues: board.tasks.map { ($0.id, $0) })

    // Old JSON: fall back to active group, keep existing protections, no new fields.
    let oldActive = byId["old-active"]
    try check(oldActive?.isRunningNow == true, "old active task should count as running")
    try check(oldActive?.canFinishFromPanel == false, "old active task must not finish")
    try check(oldActive?.isStaleOpen(now: now) == false, "old active task must not fold")
    try check(oldActive?.audit == nil && oldActive?.execution == nil && oldActive?.roundSteps == nil,
              "old JSON should leave new fields empty")
    try check(oldActive?.hasHighRisk == false, "old JSON without risk must not be high risk")
    try check(byId["old-unexp"]?.hasHighRisk == true, "old unexpected_edits should remain high risk")
    try check(byId["old-unexp"]?.isSafeBatchFinish == false, "old unexpected_edits must not batch finish")

    // Resource-limited audit is a normal idle task with a Chinese auxiliary summary.
    guard let limited = byId["limited"], let limitedAudit = limited.audit else {
        throw Failure("missing limited audit fixture")
    }
    try check(limited.isRunningNow == false && limited.canFinishFromPanel == true,
              "limited audit idle task should stay finishable")
    try check(limited.isSafeBatchFinish == true, "limited audit idle task should be batch-finishable")
    try check(limitedAudit.level == .limited && limitedAudit.fileLimit == 2000
              && limitedAudit.reasons == ["file_limit_exceeded"] && limitedAudit.affectedRounds == [1],
              "wrong limited audit decode")
    try check(BoardText.auditSummary(limitedAudit) == "文件审计受限 · 扫描上限 2000 个文件",
              "wrong limited audit text: \(BoardText.auditSummary(limitedAudit))")
    try check(BoardText.auditSummary(limitedAudit, includeRounds: true)
              == "文件审计受限 · 扫描上限 2000 个文件 · 影响 R1", "wrong limited audit round text")
    try check(limited.isRoundFlowTask == false && limited.plan?.count == 2
              && limited.roundSteps?.count == 1, "plan and round_steps should coexist")
    try check(limited.roundSteps?.first?.exitCode == 0 && limited.roundSteps?.first?.auditLevel == "limited",
              "lost round step metadata")
    try check(limited.execution == ExecutionInfo(workerRounds: 1, failedRounds: [], exitCode: 0),
              "wrong limited execution decode")

    // Diagnosis with blocked tools and incomplete audit.
    guard let auto = byId["auto-mode"], let autoAudit = auto.audit,
          let autoDiag = auto.execution?.diagnosis else { throw Failure("missing auto-mode fixture") }
    try check(autoDiag.kind == "auto_mode_unchecked" && autoDiag.blockedToolCount == 4
              && autoDiag.blockedTools == ["Bash": 4], "wrong blocked tool decode")
    try check(BoardText.diagnosisLine(autoDiag, round: 1) == "R1 自动审批未完成 · 4 次 Bash 调用未执行",
              "wrong auto-mode text: \(String(describing: BoardText.diagnosisLine(autoDiag, round: 1)))")
    try check(BoardText.diagnosisLine(autoDiag) == "自动审批未完成 · 4 次 Bash 调用未执行",
              "wrong execution-row auto-mode text")
    try check(autoAudit.level == .incomplete
              && BoardText.auditSummary(autoAudit) == "文件审计不全 · 部分文件缺少哈希，原因未确认",
              "wrong incomplete audit text")
    try check(auto.execution?.exitCode == 1 && auto.execution?.failedRounds == [1],
              "lost execution failure metadata")
    try check(auto.roundSteps?.first?.diagnosisKind == "auto_mode_unchecked"
              && auto.roundSteps?.first?.exitCode == 1
              && auto.roundSteps?.first?.auditLevel == "incomplete", "lost step diagnosis metadata")
    try check(auto.hasHighRisk == true && auto.canFinishFromPanel == true
              && auto.isSafeBatchFinish == false, "high_risk must block batch archive only")

    // Running with historical risk: counted as running, cannot finish or archive.
    let runningRisk = byId["running-risk"]
    try check(runningRisk?.isRunningNow == true, "is_running task must count as running")
    try check(runningRisk?.hasHighRisk == true, "running task should keep historical risk")
    try check(runningRisk?.canFinishFromPanel == false, "running task must not finish")
    try check(runningRisk?.isSafeBatchFinish == false, "running task must not batch finish")
    try check(runningRisk?.isStaleOpen(now: now) == false, "running task must not fold")

    // is_running overrides normal idle grouping for running count and finish guards.
    let runningIdle = byId["running-idle"]
    try check(runningIdle?.isRunningNow == true, "idle group with is_running should count as running")
    try check(runningIdle?.canFinishFromPanel == false, "running idle task must not finish")
    try check(runningIdle?.isSafeBatchFinish == false, "running idle task must not batch finish")
    try check(runningIdle?.isStaleOpen(now: now) == false, "running idle task must not fold")

    // high_risk alone blocks batch archive and stale folding, not single finish.
    let highIdle = byId["high-idle"]
    try check(highIdle?.hasHighRisk == true && highIdle?.isRunningNow == false,
              "wrong high-risk idle flags")
    try check(highIdle?.canFinishFromPanel == true, "high-risk idle task should allow single finish")
    try check(highIdle?.isSafeBatchFinish == false, "high-risk task must not batch finish")
    try check(highIdle?.isStaleOpen(now: now) == false, "high-risk task must not fold into batch section")

    // Future enum values and reasons fall back safely without raw English codes.
    guard let future = byId["future"], let futureAudit = future.audit else {
        throw Failure("missing future fixture")
    }
    try check(futureAudit.level == .unknown, "unknown audit level should fall back")
    try check(BoardText.auditSummary(futureAudit) == "文件审计状态未知 · 其他原因、未知原因",
              "wrong unknown audit text: \(BoardText.auditSummary(futureAudit))")
    guard let futureDiagnosis = future.execution?.diagnosis else { throw Failure("missing future diagnosis") }
    try check(BoardText.diagnosisLine(futureDiagnosis, round: 2) == "R2 执行异常",
              "unknown diagnosis should fall back safely")
    try check(future.plan?.count == 1 && future.roundSteps?.count == 2 && future.isRoundFlowTask == false,
              "custom plan and rounds should coexist for future fixture")
    try check(future.roundSteps?.last?.exitCode == 2 && future.roundSteps?.last?.auditLevel == "future_level",
              "unknown per-round metadata should decode")

    // Composite reasons in both English and Chinese.
    try check(BoardText.translateCompositeReason("R1 work audit_incomplete") == "R1 执行审计不全",
              "wrong English audit_incomplete translation")
    try check(BoardText.translateCompositeReason("R1 执行 审计不全") == "R1 执行审计不全",
              "wrong Chinese audit_incomplete translation")
    try check(BoardText.translateCompositeReason("R1 执行审计不全") == "R1 执行审计不全",
              "wrong joined Chinese audit_incomplete translation")
    try check(BoardText.translateCompositeReason("R1 work unexpected_edits") == "R1 执行只读改动",
              "wrong unexpected_edits translation")
    try check(BoardText.translateCompositeReason("R2 review UNVERIFIED") == "R2 复核待补证",
              "wrong UNVERIFIED translation")
    try check(BoardText.translateCompositeReason("R1 verify output_complete=false") == "R1 验证输出不全",
              "wrong output_complete translation")
    try check(BoardText.translateCompositeReason("verify R1 freshness: stale") == "R1 验证证据过期",
              "wrong freshness translation")
    try check(BoardText.translateCompositeReason("R1 work auto_mode_unchecked", diagnosis: autoDiag)
              == "R1 自动审批未完成 · 4 次 Bash 调用未执行",
              "wrong composite auto_mode translation")
    try check(BoardText.translateCompositeReason("R1 work future_code") == nil,
              "unknown composite must not leak raw code")
    try check(BoardText.translateCompositeReason("R1 work finished", diagnosis: autoDiag) == nil,
              "unknown reason must not take the diagnosis of another round")
    try check(BoardText.checkResult("accepted 补证2") == "通过 补证2"
              && BoardText.checkResult("changes_requested 补证1") == "需修改 补证1"
              && BoardText.checkResult("BLOCKED") == "受阻"
              && BoardText.checkResult("future_code") == "未知"
              && BoardText.checkResult("-") == nil, "check results should be localized")
    let fallback = try Query.session("s1").decode(Data("""
    {"session_id":"s1","tasks":[
        {"task_id":"mixed","main_session_id":"s1","title":"mixed","project":"p",
         "source_cwd":"/p","group":"attention","status":"审计不全","step":"-","age":"1秒前",
         "round_steps":[{"title":"执行","status":"completed","round":1,"role":"work","audit_level":"limited"},
                        {"title":"返工","status":"attention","round":2,"role":"rework","audit_level":"incomplete"}]}
    ]}
    """.utf8))
    try check(fallback.tasks.first?.effectiveAudit == AuditInfo(level: .incomplete, affectedRounds: [1, 2]),
              "incomplete round takes precedence when no aggregate is available")
    try check(BoardText.diagnosis("future_code") == nil, "unknown diagnosis must not leak raw code")
    try check(BoardText.auditReason("future_reason", fileLimit: nil) == "其他原因",
              "unknown audit reason must fall back safely")
}

private func testManualNote() throws {
    func task(_ note: String) throws -> BoardTask {
        let board = try Query.session("s1").decode(Data("""
        {"session_id":"s1","tasks":[{
            "task_id":"t","main_session_id":"s1","title":"Task","project":"p","source_cwd":"/p",
            "group":"idle","status":"已完成","step":"-","age":"1秒前","manual_note":\(note)
        }]}
        """.utf8))
        guard let first = board.tasks.first else { throw Failure("missing task") }
        return first
    }

    let prior = try task("""
        {"status":"conflicting","currency":"prior_round","anchor_round":1,"source":"mixed",
         "counts":{"confirmed":1,"failed":1},"active_count":2,"total_count":3}
        """)
    let plain = try task("null")
    try check(prior.manualNote.map(BoardText.manualNoteSummary) == "用户与主会话 · R1（历史） · 存在分歧 · 已确认 1、异常 1",
              "conflicting checks should show both counts")
    try check(prior.canFinishFromPanel == plain.canFinishFromPanel && prior.isSafeBatchFinish == plain.isSafeBatchFinish
              && prior.hasHighRisk == plain.hasHighRisk, "notes changed risk or archive behavior")
    let cases = [
        (#"{"source":"human","anchor_round":0,"status":"failed","currency":"current"}"#, "用户核验 · 执行前 · 异常"),
        (#"{"source":"main_session","status":"retracted","currency":"current"}"#, "主会话核验 · 轮次未知 · 已撤回"),
        (#"{"status":"mixed","counts":{"inconclusive":1,"confirmed":2,"failed":"bad"}}"#,
         "来源未知 · 轮次未知（时效未知） · 分项结果不同 · 已确认 2、待核实 1"),
        (#"{"status":"future","source":7,"counts":[],"currency":"future"}"#, "来源未知 · 轮次未知（时效未知） · 状态未知")
    ]
    for (input, expected) in cases {
        let item = try task(input)
        try check(item.manualNote.map(BoardText.manualNoteSummary) == expected, "unexpected note text for \(input)")
    }
    for value in ["null", "5", "[]"] {
        let item = try task(value)
        try check(item.manualNote == nil, "invalid or missing note should be ignored")
    }
}

private actor FinishRecorder {
    private(set) var calls: [[String]] = []
    private var shouldFail = false
    func setFail(_ value: Bool) { shouldFail = value }
    func run(_ args: [String]) throws -> Data {
        calls.append(args)
        if shouldFail { throw PanelError.board }
        return Data()
    }
}

@MainActor
private func testFinishAndStaleSection(_ data: Data) async throws {
    let focus = Focus()
    await focus.set(pane)
    let recorder = FinishRecorder()
    let ghostty = GhosttySession(paneProvider: { try await focus.read() }, cliRunner: { _ in throw PanelError.binding })
    let store = PanelStore(ghostty: ghostty,
                           cliRunner: { _ in data },
                           writeRunner: { args in try await recorder.run(args) })
    defer { store.stop() }
    store.start()
    try await eventually("initial board did not load") { store.board.sessionId == "panel-tests" }

    // staleExpanded persists across stop/start within same session and resets on stop/session switch.
    try check(!store.staleExpanded, "staleExpanded should start collapsed")
    store.toggleStaleSection()
    try check(store.staleExpanded, "toggleStaleSection did not expand")
    store.stop()
    try check(!store.staleExpanded, "stop() did not reset live staleExpanded")
    store.start()
    try await eventually("reopen did not restore staleExpanded") { store.staleExpanded }

    // finish sends exact CLI args and clears finishing state on completion.
    store.finish(taskIds: ["t1", "t2"], sessionId: "panel-tests", target: "__stale__")
    try await eventually("finish did not complete") {
        let count = await recorder.calls.count
        return !store.finishing && count == 1
    }
    try check(await recorder.calls == [["finish", "--session", "panel-tests", "t1", "t2"]],
              "unexpected finish CLI args")
    try check(store.finishError == nil && store.finishErrorTarget == nil, "unexpected finish error")

    // Failure surfaces finishError + finishErrorTarget.
    await recorder.setFail(true)
    store.finish(taskIds: ["t3"], sessionId: "panel-tests", target: "t3")
    try await eventually("failed finish did not surface error") {
        !store.finishing && store.finishError == .finishing && store.finishErrorTarget == "t3"
    }

    // Session switch clears staleExpanded and finishError.
    store.select(.all)
    try check(!store.staleExpanded && store.finishError == nil && store.finishErrorTarget == nil,
              "select(.all) retained staleExpanded or finishError")
}

@main
private enum PanelTests {
    @MainActor static func main() async {
        do {
            let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
            let reworkData = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[2]))
            try testDecode(data, reworkData)
            try testNewBoardSchema()
            try testManualNote()
            try await testProcesses()
            try await testBindings(data)
            try await testStore(data)
            try await testHistoryExpansion(data, reworkData)
            try await testFinishAndStaleSection(data)
        } catch {
            FileHandle.standardError.write(Data("Panel test failed: \(error)\n".utf8))
            exit(1)
        }
    }
}
