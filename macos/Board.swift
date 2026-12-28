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
    case scripting = "读取分屏失败，请检查 Ghostty 版本和 macos-applescript 设置。"
    case board = "读取任务失败，请检查 Python 3 和任务目录。"
    case binding = "关联失败，请确认目标分屏仍在运行。"
}

private actor GhosttySession {
    private typealias Descriptor = NSAppleEventDescriptor

    private func code(_ name: String) -> OSType {
        name.utf8.reduce(0) { ($0 << 8) | OSType($1) }
    }

    // Ghostty.sdef: properties of focused terminal of selected tab of front window.
    // Resolve the whole path in one event so ID, tty and pid describe the same pane.
    private func paneProperties() throws -> Descriptor {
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

    private func failure(_ number: Int) -> PanelError {
        switch number {
        case errAEEventNotPermitted: return .permission
        case procNotFound: return .offline
        case errAENoSuchObject, errAEIllegalIndex: return .noPane
        default: return .scripting
        }
    }

    func focusedPane() throws -> Pane {
        try Task.checkCancellation()
        guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: "com.mitchellh.ghostty").first
        else { throw PanelError.offline }
        let event = Descriptor(eventClass: kAECoreSuite, eventID: kAEGetData,
                               targetDescriptor: Descriptor(processIdentifier: app.processIdentifier),
                               returnID: AEReturnID(kAutoGenerateReturnID), transactionID: AETransactionID(kAnyTransactionID))
        event.setParam(try paneProperties(), forKeyword: keyDirectObject)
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
    func bind(_ session: String, to pane: Pane) throws {
        try Task.checkCancellation()
        _ = try DispatchCLI.run(["bind", "--session", session] + pane.arguments)
    }
}

struct PlanStep: Decodable, Equatable {
    enum Status: String, Decodable {
        case completed, pending, attention, stopped
        case inProgress = "in_progress"
    }

    let title: String
    let status: Status
}

struct BoardTask: Decodable, Identifiable, Equatable {
    let taskId: String
    let mainSessionId: String?
    let title, project, group, status, step, age: String
    let sourceCwd: String
    let finished: Bool?
    let plan: [PlanStep]?

    var id: String { taskId }
    var repository: String {
        let name = (sourceCwd as NSString).lastPathComponent
        return name.isEmpty ? project : name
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
    static func run(_ arguments: [String]) throws -> Data {
        let process = Process()
        let output = Pipe()
        guard let resources = Bundle.main.resourceURL else { throw PanelError.board }
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = ["-I", "-B", resources.appendingPathComponent("scripts/dispatch.py").path] + arguments
        process.standardOutput = output
        process.standardInput = FileHandle.nullDevice
        try process.run()
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw PanelError.board }
        return data
    }
}

@MainActor
final class PanelStore: ObservableObject {
    @Published private(set) var scope = Scope.follow
    @Published private(set) var board = Board.empty
    @Published private(set) var problem: PanelError?
    @Published private(set) var loading = false
    @Published private(set) var expansion: [String: Bool] = [:]
    @Published private(set) var bindingError: PanelError?
    @Published var search = ""

    var onPaneChange: (() -> Void)?
    private var openingPaneID: String?
    private let ghostty = GhosttySession()
    private var current: Query?
    private var probe: Task<Void, Never>?
    private var request: Task<Void, Never>?
    private var nextRefresh = Date.distantPast
    private var timer: Timer?

    func start() {
        guard timer == nil else { return }
        if current == nil { loading = true }
        timer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self, self.timer != nil else { return }
                self.refresh()
            }
        }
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
        cancelRequests()
        current = nil
        if board != .empty { board = .empty }
        if !expansion.isEmpty { expansion.removeAll() }
        if bindingError != nil { bindingError = nil }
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
        if scope == .all {
            expansion = expanded ? [id: true] : [:]
            if bindingError != nil { bindingError = nil }
        } else {
            expansion[id] = expanded
        }
    }

    // A different foreground process in the same terminal only changes the board query.
    private func accept(_ pane: Pane) -> Bool {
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
            if scope == .follow || onPaneChange != nil {
                let pane = try await ghostty.focusedPane()
                guard !Task.isCancelled, accept(pane) else { return nil }
                if scope == .follow { return .terminal(pane) }
            }
        } catch {
            guard !Task.isCancelled else { return nil }
            let reason = error as? PanelError ?? .scripting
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
        if force { nextRefresh = .distantPast }
        guard probe == nil else { return }
        if force && request != nil { return }
        probe = Task {
            guard let target = await query() else { return }
            probe = nil
            load(target)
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
            let result = await Task.detached {
                try target.decode(DispatchCLI.run(["board", "--json"] + target.arguments))
            }.result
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
                if board != snapshot { updateBoard(snapshot) }
                if problem != nil { problem = nil }
            case .failure:
                board = .empty
                problem = .board
            }
        }
    }

    private func updateBoard(_ snapshot: Board) {
        defer { board = snapshot }
        guard !expansion.isEmpty else { return }
        let ids = Set(snapshot.tasks.map(\.id))
        let retained = board.sessionId == snapshot.sessionId ? expansion.filter { ids.contains($0.key) } : [:]
        if retained.count != expansion.count { expansion = retained }
        if expansion.isEmpty, bindingError != nil { bindingError = nil }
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
                bindingError = (error as? PanelError) == .permission ? .permission : .binding
            }
        }
    }
}
