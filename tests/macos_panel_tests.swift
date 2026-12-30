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
}

@main
private enum PanelTests {
    @MainActor static func main() async {
        do {
            let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
            let reworkData = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[2]))
            try testDecode(data, reworkData)
            try await testProcesses()
            try await testBindings(data)
            try await testStore(data)
            try await testHistoryExpansion(data, reworkData)
        } catch {
            FileHandle.standardError.write(Data("Panel test failed: \(error)\n".utf8))
            exit(1)
        }
    }
}
