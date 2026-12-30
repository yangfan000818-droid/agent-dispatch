import AppKit
import Foundation

struct Pane: Equatable {
    let id: String
    let tty: String
    let pid: String

    var arguments: [String] { ["--terminal", tty, pid] }
}

enum PanelError: String, Error {
    case offline = "打开 Ghostty 后，面板会自动跟随当前标签页。"
    case noPane = "等待 Ghostty 窗口或分屏。"
    case permission = "请在系统设置的「隐私与安全性 → 自动化」中允许此应用访问 Ghostty。"
    case timeout = "等待 Ghostty 响应超时，请确认已在系统设置中允许自动化访问 Ghostty。"
    case scripting = "读取分屏失败，请检查 Ghostty 版本和 macos-applescript 设置。"
    case board = "读取任务失败，请检查 Python 3 和任务目录。"
    case binding = "关联失败，请确认目标分屏仍在运行。"
    case finishing = "结束编排失败，请确认任务未在运行且未被占用。"
}

actor GhosttySession {
    private typealias Descriptor = NSAppleEventDescriptor
    private static let eventQueue = DispatchQueue(label: "dispatch-panel.ghostty")
    // The descriptor is created and used only on eventQueue, never mutated after construction.
    nonisolated(unsafe) private static let properties = Result { try paneProperties() }
    private let paneProvider: (@Sendable () async throws -> Pane)?
    private let cliRunner: @Sendable ([String]) async throws -> Data
    private var bindTail: Task<Void, Never>?

    init(paneProvider: (@Sendable () async throws -> Pane)? = nil,
         cliRunner: (@Sendable ([String]) async throws -> Data)? = nil) {
        self.paneProvider = paneProvider
        self.cliRunner = cliRunner ?? { try await DispatchCLI.run($0, waitForReapOnCancel: true) }
    }

    private static func code(_ name: String) -> OSType {
        name.utf8.reduce(0) { ($0 << 8) | OSType($1) }
    }

    // Ghostty.sdef: properties of focused terminal of selected tab of front window.
    // Resolve the whole path in one event so ID, tty and pid describe the same pane.
    private static func paneProperties() throws -> Descriptor {
        var path = Descriptor.null()
        for name in ["GFWn", "GWsT", "GTfT", "pALL"] {
            let property = Descriptor.record()
            property.setDescriptor(Descriptor(typeCode: typeProperty), forKeyword: AEKeyword(keyAEDesiredClass))
            property.setDescriptor(path, forKeyword: AEKeyword(keyAEContainer))
            property.setDescriptor(Descriptor(enumCode: OSType(formPropertyID)), forKeyword: AEKeyword(keyAEKeyForm))
            property.setDescriptor(Descriptor(typeCode: code(name)), forKeyword: AEKeyword(keyAEKeyData))
            guard let specifier = property.coerce(toDescriptorType: typeObjectSpecifier) else {
                throw PanelError.scripting
            }
            path = specifier
        }
        return path
    }

    private static func failure(_ number: Int) -> PanelError {
        switch number {
        case errAEEventNotPermitted: return .permission
        case errAETimeout: return .timeout
        case procNotFound: return .offline
        case errAENoSuchObject, errAEIllegalIndex: return .noPane
        default: return .scripting
        }
    }

    func focusedPane() async throws -> Pane {
        try Task.checkCancellation()
        if let paneProvider { return try await paneProvider() }
        return try await withCheckedThrowingContinuation { continuation in
            Self.eventQueue.async {
                continuation.resume(with: Result { try Self.readPane() })
            }
        }
    }

    private static func readPane() throws -> Pane {
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: "com.mitchellh.ghostty")
        guard let app = apps.first(where: \.isActive) ?? apps.first else { throw PanelError.offline }
        let event = Descriptor(eventClass: kAECoreSuite, eventID: kAEGetData,
                               targetDescriptor: Descriptor(processIdentifier: app.processIdentifier),
                               returnID: AEReturnID(kAutoGenerateReturnID), transactionID: AETransactionID(kAnyTransactionID))
        event.setParam(try properties.get(), forKeyword: keyDirectObject)
        let reply: Descriptor
        do {
            reply = try event.sendEvent(options: [.waitForReply, .canInteract], timeout: 2)
        } catch {
            throw failure((error as NSError).code)
        }
        if let number = reply.paramDescriptor(forKeyword: keyErrorNumber)?.int32Value, number != 0 {
            throw failure(Int(number))
        }
        guard let pane = reply.paramDescriptor(forKeyword: keyDirectObject),
              let id = pane.forKeyword(code("ID  "))?.stringValue, !id.isEmpty,
              let tty = pane.forKeyword(code("Gtty"))?.stringValue, tty.hasPrefix("/dev/tty"),
              let pid = pane.forKeyword(code("Gpid"))?.int32Value, pid > 1
        else { throw PanelError.noPane }
        return Pane(id: id, tty: tty, pid: String(pid))
    }

    // Keep writes serialized across panel close/reopen, even if an earlier CLI call is already running.
    func bind(_ session: String, to pane: Pane) async throws {
        let previous = bindTail
        let work = Task<Void, Error> {
            await previous?.value
            try Task.checkCancellation()
            _ = try await cliRunner(["bind", "--session", session] + pane.arguments)
        }
        // The tail waits for completion without passing errors or cancellation to the next bind.
        bindTail = Task { _ = await work.result }
        try await withTaskCancellationHandler {
            try await work.value
        } onCancel: {
            work.cancel()
        }
    }
}

struct ReworkInfo: Decodable, Equatable {
    enum Phase: String, Decodable {
        case requested, active, failed, history, unknown
        case awaitingCheck = "awaiting_check"

        init(from decoder: Decoder) throws {
            let value = try decoder.singleValueContainer().decode(String.self)
            self = Phase(rawValue: value) ?? .unknown
        }
    }

    let count: Int
    let phase: Phase
    let agent: String?
    let round: Int?
    let triggerRound: Int?
    let triggerReason: String?
    let resumedFromRound: Int?
}

struct PlanStep: Decodable, Equatable {
    enum Status: String, Decodable {
        case completed, pending, attention, stopped, unknown
        case inProgress = "in_progress"

        init(from decoder: Decoder) throws {
            let value = try decoder.singleValueContainer().decode(String.self)
            self = Status(rawValue: value) ?? .unknown
        }
    }

    let title: String
    let status: Status
    let round: Int?
    let role: String?
    let roundStatus: String?
    let reworkIndex: Int?
    let triggerRound: Int?
    let triggerReason: String?
    let resumedFromRound: Int?
    let outcome: String?
    let superseded: Bool?
    let issue: String?
    let durationSec: Int?
    let stage: String?
    let commandsTotal: Int?
    let commandsPassed: Int?
    let stalled: Bool?

    init(title: String, status: Status, round: Int? = nil, role: String? = nil,
         roundStatus: String? = nil, reworkIndex: Int? = nil,
         triggerRound: Int? = nil, triggerReason: String? = nil,
         resumedFromRound: Int? = nil, outcome: String? = nil,
         superseded: Bool? = nil, issue: String? = nil,
         durationSec: Int? = nil, stage: String? = nil,
         commandsTotal: Int? = nil, commandsPassed: Int? = nil,
         stalled: Bool? = nil) {
        self.title = title
        self.status = status
        self.round = round
        self.role = role
        self.roundStatus = roundStatus
        self.reworkIndex = reworkIndex
        self.triggerRound = triggerRound
        self.triggerReason = triggerReason
        self.resumedFromRound = resumedFromRound
        self.outcome = outcome
        self.superseded = superseded
        self.issue = issue
        self.durationSec = durationSec
        self.stage = stage
        self.commandsTotal = commandsTotal
        self.commandsPassed = commandsPassed
        self.stalled = stalled
    }
}

struct BoardTask: Decodable, Identifiable, Equatable {
    let taskId: String
    let mainSessionId: String?
    let title, project, group, status, step, age: String
    let sourceCwd: String
    let updatedAt: String?
    let worktreeActive: Bool?
    let finished: Bool?
    let attentionReason: String?
    let attentionRound: Int?
    let verify: String?
    let review: String?
    let finalization: String?
    let runningSec: Int?
    let runningStage: String?
    let round: Int?
    let rework: ReworkInfo?
    let plan: [PlanStep]?

    static let staleThresholdSeconds: TimeInterval = 3 * 24 * 3600

    var id: String { taskId }
    var repository: String {
        let name = (sourceCwd as NSString).lastPathComponent
        return name.isEmpty ? project : name
    }

    var updatedDate: Date? {
        guard let raw = updatedAt, !raw.isEmpty else { return nil }
        if let date = try? Date(raw, strategy: .iso8601) { return date }
        return try? Date(raw, strategy: Date.ISO8601FormatStyle(includingFractionalSeconds: true))
    }

    var isNative: Bool { taskId.hasPrefix("native:") }

    var isRunningAttention: Bool {
        guard group == "attention", let reason = attentionReason else { return false }
        return reason == "heartbeat_stale" || reason == "stale_running_round" || reason.hasPrefix("idle_")
    }

    var isHighRiskAttention: Bool {
        guard group == "attention", let reason = attentionReason else { return false }
        return isRunningAttention || reason.hasPrefix("apply_state=") || reason.contains("unexpected_edits")
    }

    func isStaleOpen(now: Date = Date()) -> Bool {
        guard finished != true, group != "active", !isHighRiskAttention else { return false }
        guard let date = updatedDate else { return false }
        return now.timeIntervalSince(date) >= Self.staleThresholdSeconds
    }

    var canFinishFromPanel: Bool {
        guard finished != true, !isNative, group != "active", !isRunningAttention else { return false }
        guard let session = mainSessionId, !session.isEmpty else { return false }
        return true
    }

    var isSafeBatchFinish: Bool {
        canFinishFromPanel && worktreeActive != true && !isHighRiskAttention
    }
}

struct Board: Decodable, Equatable {
    let sessionId: String?
    let tasks: [BoardTask]

    static let empty = Board(sessionId: nil, tasks: [])
}

enum Scope: Equatable {
    case follow
    case pinned(String)
    case all
}

enum Query: Equatable {
    case terminal(Pane)
    case session(String)
    case all

    var arguments: [String] {
        switch self {
        case let .terminal(pane): return pane.arguments + ["--include-finished"]
        case let .session(id): return ["--session", id, "--include-finished"]
        case .all: return ["--all"]
        }
    }

    func decode(_ data: Data) throws -> Board {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let board = try decoder.decode(Board.self, from: data)
        if self == .all { return board }
        if case let .session(expected) = self, board.sessionId != expected { throw PanelError.board }
        guard let session = board.sessionId else { return .empty }
        guard board.tasks.allSatisfy({ $0.mainSessionId == session }) else { throw PanelError.board }
        return board
    }
}

enum DispatchCLI {
    static func run(_ arguments: [String], executableURL: URL = URL(fileURLWithPath: "/usr/bin/python3"),
                    scriptPath: String? = nil, timeout: TimeInterval = 5,
                    waitForReapOnCancel: Bool = false) async throws -> Data {
        try Task.checkCancellation()
        guard let script = scriptPath ?? Bundle.main.resourceURL?.appendingPathComponent("scripts/dispatch.py").path,
              timeout > 0 else { throw PanelError.board }
        let session = ProcessSession(waitForReapOnCancel: waitForReapOnCancel)
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                session.launch(executableURL, ["-I", "-B", script] + arguments, timeout, continuation)
            }
        } onCancel: {
            session.cancel(CancellationError())
        }
    }
}

private final class ProcessSession: @unchecked Sendable {
    private enum State {
        case prelaunch, launching, running(pid_t), terminating(pid_t, Error), completed
    }

    private let lock = NSLock()
    private let process = Process()
    private let output = Pipe()
    private var timer: DispatchSourceTimer?
    private var keepAliveUntilExit: ProcessSession?
    private let waitForReapOnCancel: Bool
    private var state = State.prelaunch
    private var pendingStop: Error?
    private var continuation: CheckedContinuation<Data, Error>?
    private var stdout = Data()
    private var reachedEOF = false
    private var exitStatus: Int32?

    init(waitForReapOnCancel: Bool) {
        self.waitForReapOnCancel = waitForReapOnCancel
        process.standardOutput = output
        process.standardInput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        process.terminationHandler = { [weak self] task in self?.exited(task.terminationStatus) }
        output.fileHandleForReading.readabilityHandler = { [weak self] handle in self?.read(handle) }
    }

    func launch(_ url: URL, _ arguments: [String], _ timeout: TimeInterval,
                _ continuation: CheckedContinuation<Data, Error>) {
        process.executableURL = url
        process.arguments = arguments
        let shouldLaunch = lock.withLock {
            self.continuation = continuation
            guard pendingStop == nil else { return false }
            state = .launching
            let timer = DispatchSource.makeTimerSource()
            self.timer = timer
            timer.setEventHandler { [weak self] in self?.cancel(PanelError.board) }
            timer.schedule(deadline: .now() + timeout)
            timer.activate()
            return true
        }
        guard shouldLaunch else {
            finishIfNeeded(launchError: CancellationError())
            return
        }
        do {
            try process.run()
        } catch {
            finishIfNeeded(launchError: error)
            return
        }

        // A fast process can already have exited and completed on another thread.
        let pid = process.processIdentifier
        let shouldTerminate = lock.withLock {
            guard case .launching = state else { return false }
            if let pendingStop {
                state = .terminating(pid, pendingStop)
                return true
            }
            state = .running(pid)
            return false
        }
        if shouldTerminate { terminate(pid) }
    }

    func cancel(_ error: Error) {
        let pid: pid_t? = lock.withLock {
            switch state {
            case .prelaunch, .launching:
                if pendingStop == nil { pendingStop = error }
                return nil
            case let .running(pid):
                state = .terminating(pid, error)
                return pid
            case .terminating, .completed:
                return nil
            }
        }
        if let pid { terminate(pid) }
    }

    private func terminate(_ pid: pid_t) {
        lock.withLock {
            guard pid > 0, exitStatus == nil, process.isRunning else { return }
            // A cancelled query can return before escalation. Keep the session until the child exits.
            keepAliveUntilExit = self
            kill(pid, SIGTERM)
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.5) { [weak self] in
                guard let self else { return }
                self.lock.withLock {
                    guard self.exitStatus == nil, self.process.isRunning else { return }
                    kill(pid, SIGKILL)
                }
            }
        }
        finishIfNeeded()
    }

    private func read(_ handle: FileHandle) {
        let eof = lock.withLock {
            guard continuation != nil, !reachedEOF else { return false }
            let bytes = handle.availableData
            stdout.append(bytes)
            reachedEOF = bytes.isEmpty
            return reachedEOF
        }
        if eof {
            handle.readabilityHandler = nil
            finishIfNeeded()
        }
    }

    private func exited(_ status: Int32) {
        let needsDrain = lock.withLock {
            exitStatus = status
            keepAliveUntilExit = nil
            return !reachedEOF
        }
        finishIfNeeded()
        // A descendant can inherit stdout and keep the pipe open indefinitely.
        if needsDrain {
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.1) { [weak self] in
                self?.finishIfNeeded(drainExpired: true)
            }
        }
    }

    private func finishIfNeeded(launchError: Error? = nil, drainExpired: Bool = false) {
        lock.lock()
        guard let continuation else { lock.unlock(); return }
        let result: Result<Data, Error>
        if let launchError {
            result = .failure(pendingStop ?? launchError)
        } else if case let .terminating(_, error) = state {
            // Queries can return immediately, but binds must hold the FIFO barrier until reap.
            guard !waitForReapOnCancel || exitStatus != nil else { lock.unlock(); return }
            result = .failure(error)
        } else {
            guard let exitStatus, reachedEOF || drainExpired else { lock.unlock(); return }
            if let pendingStop {
                result = .failure(pendingStop)
            } else {
                result = exitStatus == 0 ? .success(stdout) : .failure(PanelError.board)
            }
        }
        state = .completed
        self.continuation = nil
        lock.unlock()

        timer?.cancel()
        output.fileHandleForReading.readabilityHandler = nil
        try? output.fileHandleForReading.close()
        continuation.resume(with: result)
    }
}

@MainActor
final class PanelStore: ObservableObject {
    @Published private(set) var scope = Scope.follow
    @Published private(set) var board = Board.empty
    @Published private(set) var problem: PanelError?
    @Published private(set) var loading = false
    @Published private(set) var expansion: [String: Bool] = [:]
    @Published private(set) var expandedHistory: Set<String> = []
    @Published private(set) var staleExpanded = false
    @Published private(set) var bindingError: PanelError?
    @Published private(set) var finishing = false
    @Published private(set) var finishError: PanelError?
    @Published private(set) var finishErrorTarget: String?
    @Published var confirmingFinishTarget: String?
    @Published var search = ""

    var onPaneChange: (() -> Void)?
    private var openingPaneID: String?
    private var rememberedHistory: [String: Set<String>] = [:]
    private var rememberedStaleExpanded: [String: Bool] = [:]
    private var permissionDeniedThisPresentation = false
    private var consecutiveFailures = 0
    private let ghostty: GhosttySession
    private let cliRunner: @Sendable ([String]) async throws -> Data
    private let writeRunner: @Sendable ([String]) async throws -> Data
    private var finishTail: Task<Void, Never>?
    private var presentationToken: UInt64 = 0
    private var current: Query?
    private var probe: Task<Void, Never>?
    private var request: Task<Void, Never>?
    private var nextRefresh = Date.distantPast
    private var timer: Timer?

    init(ghostty: GhosttySession = GhosttySession(),
         cliRunner: (@Sendable ([String]) async throws -> Data)? = nil,
         writeRunner: (@Sendable ([String]) async throws -> Data)? = nil) {
        self.ghostty = ghostty
        self.cliRunner = cliRunner ?? { try await DispatchCLI.run($0) }
        self.writeRunner = writeRunner ?? cliRunner ?? { try await DispatchCLI.run($0, waitForReapOnCancel: true) }
    }

    func start() {
        guard timer == nil else { return }
        permissionDeniedThisPresentation = false
        if current == nil { loading = true }
        timer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self, self.timer != nil else { return }
                self.refresh()
            }
        }
        timer?.tolerance = 0.15
        refresh()
    }

    func stop() {
        timer?.invalidate()
        timer = nil
        openingPaneID = nil
        clear()
    }

    private func cancelRequests() {
        probe?.cancel()
        probe = nil
        request?.cancel()
        request = nil
    }

    private func clear(_ error: PanelError? = nil) {
        presentationToken &+= 1
        cancelRequests()
        consecutiveFailures = 0
        current = nil
        if board != .empty { board = .empty }
        if !expansion.isEmpty { expansion.removeAll() }
        if !expandedHistory.isEmpty { expandedHistory.removeAll() }
        if staleExpanded { staleExpanded = false }
        if bindingError != nil { bindingError = nil }
        if finishing { finishing = false }
        if finishError != nil { finishError = nil }
        if finishErrorTarget != nil { finishErrorTarget = nil }
        if confirmingFinishTarget != nil { confirmingFinishTarget = nil }
        if !search.isEmpty { search = "" }
        if problem != error { problem = error }
        if loading { loading = false }
        nextRefresh = .distantPast
    }

    func select(_ mode: Scope) {
        clear()
        scope = mode
        loading = true
        refresh()
    }

    func toggle(_ id: String, expandedByDefault: Bool) {
        let expanded = !(expansion[id] ?? expandedByDefault)
        if !expanded && confirmingFinishTarget == id {
            confirmingFinishTarget = nil
        }
        if scope == .all {
            expansion = expanded ? [id: true] : [:]
            if bindingError != nil { bindingError = nil }
        } else {
            expansion[id] = expanded
        }
    }

    private var currentHistoryKey: String { board.sessionId ?? "__all__" }

    func toggleHistory(_ id: String) {
        if expandedHistory.contains(id) {
            expandedHistory.remove(id)
        } else {
            expandedHistory.insert(id)
        }
        let key = currentHistoryKey
        if expandedHistory.isEmpty {
            rememberedHistory.removeValue(forKey: key)
        } else {
            rememberedHistory[key] = expandedHistory
        }
    }

    func toggleStaleSection() {
        staleExpanded.toggle()
        let key = currentHistoryKey
        if staleExpanded {
            rememberedStaleExpanded[key] = true
        } else {
            rememberedStaleExpanded.removeValue(forKey: key)
        }
    }

    // A different foreground process in the same terminal only changes the board query.
    private func accept(_ pane: Pane) -> Bool {
        permissionDeniedThisPresentation = false
        if let openingPaneID, pane.id != openingPaneID, let onPaneChange {
            onPaneChange()
            return false
        }
        openingPaneID = pane.id
        return true
    }

    private func query() async -> Query? {
        guard !Task.isCancelled else { return nil }
        do {
            if scope == .follow || (onPaneChange != nil && !permissionDeniedThisPresentation) {
                let pane = try await ghostty.focusedPane()
                guard !Task.isCancelled, accept(pane) else { return nil }
                if scope == .follow { return .terminal(pane) }
            }
        } catch {
            guard !Task.isCancelled else { return nil }
            let reason = error as? PanelError ?? .scripting
            if reason == .permission { permissionDeniedThisPresentation = true }
            if openingPaneID != nil, reason == .noPane || reason == .offline, let onPaneChange {
                onPaneChange()
                return nil
            }
            if scope == .follow {
                clear(reason)
                return nil
            }
        }
        if case let .pinned(session) = scope { return .session(session) }
        return .all
    }

    func refresh(force: Bool = false) {
        if problem == .permission && !force { return }
        if force {
            permissionDeniedThisPresentation = false
            nextRefresh = .distantPast
            if problem != nil {
                loading = true
                problem = nil
            }
        }
        guard probe == nil else { return }
        if force && request != nil { return }
        probe = Task {
            guard let target = await query() else { return }
            probe = nil
            load(target)
        }
    }

    private nonisolated static func fetch(_ target: Query, using run: @Sendable ([String]) async throws -> Data) async -> Result<Board, Error> {
        do {
            try Task.checkCancellation()
            let data = try await run(["board", "--json"] + target.arguments)
            try Task.checkCancellation()
            return .success(try target.decode(data))
        } catch {
            return .failure(error)
        }
    }

    private func load(_ target: Query) {
        if target != current {
            if current != nil || problem != nil { clear() }
            current = target
            if !loading { loading = true }
        }
        guard request == nil, Date() >= nextRefresh else { return }
        request = Task {
            let result = await Self.fetch(target, using: cliRunner)
            // A response for a previous tab must never repaint the new one.
            guard let latest = await query() else { return }
            request = nil
            guard latest == target else {
                load(latest)
                return
            }
            if loading { loading = false }
            nextRefresh = Date().addingTimeInterval(2)
            switch result {
            case let .success(snapshot):
                consecutiveFailures = 0
                if board != snapshot { updateBoard(snapshot) }
                if problem != nil { problem = nil }
            case .failure:
                consecutiveFailures += 1
                if consecutiveFailures >= 2 || board.tasks.isEmpty {
                    board = .empty
                    problem = .board
                }
            }
        }
    }

    private func updateBoard(_ snapshot: Board) {
        let wasEmpty = board == .empty
        let sameSession = board.sessionId == snapshot.sessionId
        let ids = Set(snapshot.tasks.map(\.id))
        let key = snapshot.sessionId ?? "__all__"
        defer { board = snapshot }
        if !expansion.isEmpty {
            let retained = sameSession ? expansion.filter { ids.contains($0.key) } : [:]
            if retained.count != expansion.count { expansion = retained }
            if expansion.isEmpty, bindingError != nil { bindingError = nil }
        }
        if wasEmpty && expandedHistory.isEmpty {
            let restored = (rememberedHistory[key] ?? []).intersection(ids)
            if !restored.isEmpty { expandedHistory = restored }
            if restored.isEmpty {
                rememberedHistory.removeValue(forKey: key)
            } else {
                rememberedHistory[key] = restored
            }
        } else if !expandedHistory.isEmpty {
            let retainedHistory = sameSession ? expandedHistory.intersection(ids) : []
            if retainedHistory.count != expandedHistory.count { expandedHistory = retainedHistory }
            if sameSession {
                if retainedHistory.isEmpty {
                    rememberedHistory.removeValue(forKey: key)
                } else {
                    rememberedHistory[key] = retainedHistory
                }
            }
        }
        if wasEmpty && !staleExpanded {
            if rememberedStaleExpanded[key] == true { staleExpanded = true }
        } else if !sameSession && staleExpanded {
            staleExpanded = false
        }
    }

    func finish(taskIds: [String], sessionId: String, target: String) {
        guard !taskIds.isEmpty, !sessionId.isEmpty, !finishing else { return }
        confirmingFinishTarget = nil
        finishing = true
        finishError = nil
        finishErrorTarget = nil
        let token = presentationToken
        let runner = writeRunner
        let args = ["finish", "--session", sessionId] + taskIds
        let previous = finishTail
        let work = Task<Void, Never> { @MainActor [weak self] in
            await previous?.value
            let succeeded: Bool
            do {
                _ = try await runner(args)
                succeeded = true
            } catch {
                succeeded = false
            }
            guard let self, self.presentationToken == token else { return }
            self.finishing = false
            if !succeeded {
                self.finishError = .finishing
                self.finishErrorTarget = target
            }
            self.refresh(force: true)
        }
        finishTail = work
    }

    func bind(_ session: String) {
        cancelRequests()
        bindingError = nil
        loading = true
        probe = Task {
            do {
                let pane = try await ghostty.focusedPane()
                guard !Task.isCancelled, accept(pane) else { return }
                try await ghostty.bind(session, to: pane)
                let latest = try await ghostty.focusedPane()
                guard !Task.isCancelled, accept(latest) else { return }
                guard latest == pane else { throw PanelError.binding }
                probe = nil
                clear()
                scope = .follow
                load(.terminal(latest))
            } catch {
                guard !Task.isCancelled else { return }
                probe = nil
                loading = false
                if (error as? PanelError) == .permission {
                    permissionDeniedThisPresentation = true
                    bindingError = .permission
                } else {
                    bindingError = .binding
                }
            }
        }
    }
}
