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

private func testDecode(_ data: Data) throws {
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
}

@main
private enum PanelTests {
    @MainActor static func main() async {
        do {
            let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
            try testDecode(data)
            try await testProcesses()
            try await testBindings(data)
            try await testStore(data)
        } catch {
            FileHandle.standardError.write(Data("Panel test failed: \(error)\n".utf8))
            exit(1)
        }
    }
}
