import SwiftUI

private extension Scope {
    var label: String {
        switch self {
        case .follow: return "跟随当前会话"
        case .pinned: return "已固定会话"
        case .all: return "全部任务"
        }
    }

    var symbol: String {
        switch self {
        case .follow: return "rectangle.on.rectangle"
        case .pinned: return "pin.fill"
        case .all: return "square.grid.2x2"
        }
    }
}

struct PanelView: View {
    @ObservedObject var store: PanelStore
    let close: () -> Void

    private var tasks: [BoardTask] {
        guard !store.search.isEmpty else { return store.board.tasks }
        return store.board.tasks.filter { task in
            [task.title, task.sourceCwd, task.id, task.mainSessionId ?? ""].contains {
                $0.localizedCaseInsensitiveContains(store.search)
            }
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 6) {
                Image(systemName: "square.stack.3d.up.fill").foregroundStyle(.teal)
                Text("Agent Dispatch")
                    .font(.system(size: 14, weight: .semibold))
                    .lineLimit(1).minimumScaleFactor(0.85)
                Spacer(minLength: 4)
                Menu {
                    Button("跟随当前会话") { store.select(.follow) }
                    Button("固定当前会话") {
                        if let session = store.board.sessionId { store.select(.pinned(session)) }
                    }
                    .disabled(store.board.sessionId == nil)
                    Button("全部任务") { store.select(.all) }
                    Divider()
                    Button("关闭面板", action: close)
                } label: {
                    Label(store.scope.label, systemImage: store.scope.symbol)
                        .font(.callout)
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
                .help(store.scope.label)
            }
            .padding(.horizontal, 14)
            .frame(height: 36)
            content
        }
        .background(.ultraThinMaterial)
    }

    private var content: some View {
        VStack(spacing: 0) {
            Divider()
            if store.scope == .all {
                TextField("搜索项目、任务或会话", text: $store.search)
                    .textFieldStyle(.roundedBorder)
                    .padding(.horizontal, 14).padding(.top, 12)
            }
            if store.loading && store.board.tasks.isEmpty {
                ProgressView().controlSize(.small).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let problem = store.problem {
                emptyView("暂时无法连接", icon: "exclamationmark.triangle", note: problem.rawValue) {
                    Button("重试") { store.refresh(force: true) }
                }
            } else if store.scope == .follow && store.board.sessionId == nil {
                emptyView("当前分屏未关联会话", icon: "rectangle.split.2x1",
                          note: "在这个分屏派发任务，或从全部任务中\n选择一个会话关联到当前分屏。") {
                    Button("选择已有会话") { store.select(.all) }
                }
            } else if tasks.isEmpty && !store.search.isEmpty {
                emptyView("未找到匹配的任务", icon: "magnifyingglass", note: "试试项目名或会话 ID。") {
                    Button("清除搜索") { store.search = "" }
                }
            } else if tasks.isEmpty {
                emptyView("暂无任务", icon: "checkmark.circle", note: "有新任务时会自动显示在这里。") {
                    EmptyView()
                }
            } else {
                taskList.id(store.board.sessionId).disabled(store.loading)
            }
            Divider()
            HStack(spacing: 6) {
                Image(systemName: store.scope.symbol)
                Text(store.board.sessionId ?? (store.scope == .all ? "包含历史任务" : "Ghostty"))
                    .lineLimit(1).truncationMode(.middle)
                    .textSelection(.enabled)
                Spacer()
                Button { store.refresh(force: true) } label: {
                    Image(systemName: "arrow.clockwise").frame(width: 22, height: 22)
                }
                .buttonStyle(.plain).help("刷新")
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            .padding(.horizontal, 16)
            .frame(height: 36)
        }
    }

    private var taskList: some View {
        let visible = tasks
        let open = visible.filter { $0.finished != true }
        let running = open.filter { $0.group == "active" }
        let current = store.scope == .all ? open : running + open.filter { $0.group != "active" }
        let history = visible.filter { $0.finished == true }
        return VStack(spacing: 0) {
            HStack(spacing: 14) {
                counter("进行中", count: running.count, color: .teal)
                counter("需关注", count: current.filter { $0.group == "attention" }.count, color: .orange)
                Spacer()
                Text("共 \(visible.count) 项").foregroundStyle(.secondary)
            }
            .font(.callout)
            .padding(.horizontal, 18)
            .padding(.vertical, 14)
            ScrollView {
                LazyVStack(spacing: 9) {
                    ForEach(current) { task in
                        card(task, showPlan: true)
                    }
                    if !history.isEmpty {
                        HStack {
                            Text("已结束 · \(history.count)").fixedSize()
                            Rectangle().fill(.quaternary).frame(height: 1)
                        }
                        .font(.caption.weight(.medium)).foregroundStyle(.secondary)
                        .padding(.horizontal, 4).padding(.vertical, 5)
                        ForEach(history) { task in
                            card(task, showPlan: current.isEmpty && task.id == history.first?.id)
                        }
                    }
                }
                .padding(.horizontal, 12)
                .padding(.bottom, 12)
            }
        }
    }

    private func card(_ task: BoardTask, showPlan: Bool) -> some View {
        let expandedByDefault = store.scope != .all && showPlan && task.plan?.isEmpty == false
        let expanded = store.expansion[task.id] ?? expandedByDefault
        return TaskCard(task: task, store: store, expandedByDefault: expandedByDefault,
                        expanded: expanded, session: store.scope == .all ? task.mainSessionId : nil,
                        binding: expanded && store.loading, bindingError: expanded ? store.bindingError : nil)
            .equatable()
            .id(task.id)
    }

    private func counter(_ title: String, count: Int, color: Color) -> some View {
        HStack(spacing: 6) {
            Circle().fill(color).frame(width: 7, height: 7)
            Text(title)
            Text("\(count)").bold().monospacedDigit()
        }
    }

    private func emptyView<Actions: View>(_ title: String, icon: String, note: String,
                                          @ViewBuilder actions: () -> Actions) -> some View {
        VStack(spacing: 12) {
            Image(systemName: icon)
                .font(.system(size: 26, weight: .medium))
                .foregroundStyle(.teal)
                .frame(width: 62, height: 62)
                .background(.teal.opacity(0.11), in: Circle())
            Text(title).font(.system(size: 16, weight: .semibold))
            Text(note).foregroundStyle(.secondary).multilineTextAlignment(.center).lineSpacing(4)
            actions().padding(.top, 4)
        }
        .padding(28)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

private struct TaskFlow: View, Equatable {
    let steps: [PlanStep]

    var body: some View {
        let next = steps.firstIndex { $0.status == .pending }
        LazyVStack(spacing: 0) {
            ForEach(steps.indices, id: \.self) { index in
                let step = steps[index]
                let current = step.status == .inProgress
                if index > 0 {
                    let concurrent = current && steps[index - 1].status == .inProgress
                    Image(systemName: concurrent ? "plus" : "arrow.down")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(current ? Color.teal : .secondary)
                        .frame(height: 15)
                        .accessibilityHidden(true)
                }
                HStack(spacing: 8) {
                    Image(systemName: step.symbol)
                        .foregroundStyle(step.tint)
                        .frame(width: 16)
                        .accessibilityHidden(true)
                    Text(step.title)
                        .font(.callout.weight(current ? .semibold : .regular))
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                    Text(step.label(isNext: next == index))
                        .font(.caption.weight(.medium))
                        .foregroundStyle(step.tint)
                        .fixedSize()
                }
                .padding(.horizontal, 10).padding(.vertical, 8)
                .background(current ? Color.teal.opacity(0.12) : Color.primary.opacity(0.035),
                            in: RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8)
                    .stroke(current ? Color.teal.opacity(0.65) : Color.primary.opacity(0.08)))
                .accessibilityElement(children: .combine)
            }
        }
    }
}

private extension PlanStep {
    var symbol: String {
        switch status {
        case .completed: return "checkmark.circle.fill"
        case .inProgress: return "record.circle"
        case .pending: return "circle.dashed"
        case .attention: return "exclamationmark.triangle.fill"
        case .stopped: return "minus.circle"
        }
    }

    var tint: Color {
        switch status {
        case .completed: return .green
        case .inProgress: return .teal
        case .pending, .stopped: return .secondary
        case .attention: return .orange
        }
    }

    func label(isNext: Bool) -> String {
        switch status {
        case .completed: return "已完成"
        case .inProgress: return "进行中"
        case .pending: return isNext ? "下一步" : "待办"
        case .attention: return "需关注"
        case .stopped: return "未完成"
        }
    }
}

private struct TaskCard: View, Equatable {
    let task: BoardTask
    let store: PanelStore
    let expandedByDefault: Bool
    let expanded: Bool
    let session: String?
    let binding: Bool
    let bindingError: PanelError?
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    nonisolated static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.task == rhs.task && lhs.store === rhs.store && lhs.expandedByDefault == rhs.expandedByDefault
            && lhs.expanded == rhs.expanded && lhs.session == rhs.session
            && lhs.binding == rhs.binding && lhs.bindingError == rhs.bindingError
    }

    private var tint: Color {
        switch task.group {
        case "active": return .teal
        case "attention": return .orange
        case "passed": return .green
        default: return .secondary
        }
    }

    private var canExpand: Bool { task.plan?.isEmpty == false || session != nil }

    private var header: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(task.title)
                    .font(.system(size: 14, weight: .semibold))
                    .multilineTextAlignment(.leading)
                    .lineLimit(expanded || !canExpand ? nil : 2)
                Spacer(minLength: 0)
                Text(task.status)
                    .font(.caption.weight(.medium))
                    .foregroundStyle(tint)
                    .padding(.horizontal, 7).padding(.vertical, 3)
                    .background(tint.opacity(0.12), in: Capsule())
                    .fixedSize()
            }
            HStack(spacing: 6) {
                Text(task.repository).truncationMode(.middle).help(task.sourceCwd)
                if let steps = task.plan, !steps.isEmpty {
                    Text("·")
                    Text("\(steps.lazy.filter { $0.status == .completed }.count)/\(steps.count) 步已完成")
                        .monospacedDigit().layoutPriority(1)
                } else if task.step != "-" {
                    Text("·")
                    Text(task.step).layoutPriority(1)
                }
                Spacer(minLength: 0)
                Text(task.age)
                if canExpand {
                    Image(systemName: "chevron.down").font(.caption2)
                        .rotationEffect(.degrees(expanded ? 180 : 0))
                        .accessibilityHidden(true)
                }
            }
            .font(.caption).foregroundStyle(.secondary).lineLimit(1)
            if task.group == "attention", let reason = task.attentionReason, !reason.isEmpty {
                Text(reason).font(.caption2).foregroundStyle(.orange)
                    .lineLimit(1).truncationMode(.tail)
            }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if canExpand {
                Button {
                    withAnimation(reduceMotion ? nil : .easeOut(duration: 0.18)) {
                        store.toggle(task.id, expandedByDefault: expandedByDefault)
                    }
                } label: {
                    header.contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityValue(expanded ? "已展开" : "已收起")
            } else {
                header
            }
            if expanded, let session {
                Divider()
                Text(session).font(.caption).textSelection(.enabled)
                HStack {
                    Button("关联到当前分屏") { store.bind(session) }
                    Button("固定此会话") { store.select(.pinned(session)) }
                    if binding { ProgressView().controlSize(.small) }
                }
                if let bindingError {
                    Text(bindingError.rawValue).font(.callout).foregroundStyle(.orange)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            if expanded, let steps = task.plan, !steps.isEmpty {
                Divider()
                TaskFlow(steps: steps).equatable()
            }
        }
        .padding(14)
        .background(.background.opacity(0.72), in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(.primary.opacity(0.065)))
    }
}
