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

private func formatDuration(_ seconds: Int) -> String {
    let total = max(0, seconds)
    if total < 60 { return "\(total)s" }
    if total < 3600 {
        let m = total / 60
        let s = total % 60
        return s == 0 ? "\(m)m" : String(format: "%dm%02ds", m, s)
    }
    let h = total / 3600
    let m = (total % 3600) / 60
    return m == 0 ? "\(h)h" : String(format: "%dh%02dm", h, m)
}

private func formattedStage(_ stage: String?) -> String? {
    switch stage {
    case "preparing": return "准备中"
    case "verifying": return "验证中"
    case "capturing_snapshot": return "保存快照"
    case "agent_running": return "运行中"
    default: return nil
    }
}

private func formattedTriggerReason(_ reason: String?, round: Int?) -> String? {
    guard let reason, !reason.isEmpty else { return nil }
    let prefix = round.map { "R\($0) " } ?? ""
    switch reason {
    case "review_changes_requested": return "\(prefix)复核打回"
    case "verify_fail": return "\(prefix)验证未通过"
    case "verify_error": return "\(prefix)验证出错"
    case "finalization_changes_requested": return "\(prefix)终审要求修改"
    case "review_blocked": return "\(prefix)复核受阻"
    case "worker_failed": return "\(prefix)上轮执行失败"
    default: return nil
    }
}

private extension BoardTask {
    var isFinished: Bool { finished == true }
    var reworkCount: Int { rework?.count ?? 0 }

    var isStalled: Bool {
        group == "attention" && (
            attentionReason == "heartbeat_stale" || attentionReason?.hasPrefix("idle_") == true
        )
    }

    var isReworkRequested: Bool {
        !isFinished && group == "attention" && (
            rework?.phase == .requested
                || ["review_changes_requested", "verify_fail", "finalization_changes_requested"]
                    .contains(attentionReason ?? "")
        )
    }

    var isReworkRunning: Bool {
        !isFinished && group == "active" && (rework?.phase == .active || status == "返工中")
    }

    var isReworkStalled: Bool {
        !isFinished && isStalled && rework?.phase == .active
    }

    var isReworkAwaitingCheck: Bool {
        !isFinished && group == "idle" && (rework?.phase == .awaitingCheck || status == "已返工")
    }

    var isInReworkCycle: Bool {
        !isFinished && (
            isReworkRunning || (isRunningNow && rework?.phase == .active)
                || isReworkStalled || isReworkAwaitingCheck
                || rework?.phase == .failed
                || (isReworkRequested && reworkCount > 0)
        )
    }

    var priorityRank: Int {
        if isRunningNow { return 0 }
        if group == "attention" { return 1 }
        if isReworkAwaitingCheck { return 2 }
        if group == "idle" { return 3 }
        return 4
    }

    var flowBannerContent: (icon: String, tint: Color, text: String)? {
        guard !isFinished, let rework else { return nil }
        if isRoundFlowTask {
            guard rework.phase == .requested,
                  rework.triggerReason == "finalization_changes_requested" else { return nil }
            let trigger = formattedTriggerReason(rework.triggerReason, round: rework.triggerRound) ?? "终审要求修改"
            let suffix = rework.count > 0 ? "（已返工 \(rework.count) 次）" : ""
            return ("arrow.uturn.backward", .orange, "\(trigger) · 待返工\(suffix)")
        }
        let agentSuffix = rework.agent.map { " · \($0)" } ?? ""
        let triggerSuffix = formattedTriggerReason(rework.triggerReason, round: rework.triggerRound)
            .map { "（\($0)）" } ?? ""
        switch rework.phase {
        case .active:
            if isStalled {
                return ("exclamationmark.triangle.fill", .orange,
                        "第 \(max(1, rework.count)) 次返工卡顿\(agentSuffix)")
            }
            if group == "attention" { return nil }
            return ("arrow.counterclockwise", .indigo,
                    "第 \(max(1, rework.count)) 次返工\(agentSuffix)\(triggerSuffix)")
        case .awaitingCheck:
            guard group != "attention" else { return nil }
            return ("arrow.counterclockwise", .indigo,
                    "已完成第 \(max(1, rework.count)) 次返工 · 待验证/复核")
        case .requested:
            let trigger = formattedTriggerReason(rework.triggerReason, round: rework.triggerRound) ?? "被打回"
            let suffix = rework.count > 0 ? "（已返工 \(rework.count) 次）" : ""
            return ("arrow.uturn.backward", .orange, "\(trigger) · 待返工\(suffix)")
        case .failed:
            return ("exclamationmark.triangle.fill", .orange,
                    "第 \(max(1, rework.count)) 次返工失败\(agentSuffix)")
        case .history, .unknown:
            return nil
        }
    }

    var hasAcceptanceData: Bool {
        [verify, review, finalization].contains { value in
            guard let value else { return false }
            return !value.isEmpty && value != "-"
        }
    }

    var formattedAttentionReason: String? {
        guard let reason = attentionReason, !reason.isEmpty else { return nil }
        let targetRound = attentionRound ?? (rework?.phase == .requested ? rework?.triggerRound : nil)
        let roundPrefix = targetRound.flatMap { $0 > 0 ? "R\($0) " : nil } ?? ""
        switch reason {
        case "review_changes_requested":
            return isFinished ? "\(roundPrefix)复核未通过" : "\(roundPrefix)复核打回 · 待返工"
        case "verify_fail":
            return isFinished ? "\(roundPrefix)验证未通过" : "\(roundPrefix)验证未通过 · 待返工"
        case "verify_error":
            return "\(roundPrefix)验证出错"
        case "review_error":
            return "\(roundPrefix)复核出错"
        case "finalization_changes_requested":
            return isFinished ? "\(roundPrefix)终审未通过" : "\(roundPrefix)终审要求修改 · 待返工"
        case "review_blocked":
            return isFinished ? "\(roundPrefix)复核受阻" : "\(roundPrefix)复核受阻 · 需先解除阻塞"
        case "finalization_blocked":
            return isFinished ? "\(roundPrefix)终审受阻" : "\(roundPrefix)终审受阻 · 需先解除阻塞"
        case "heartbeat_stale":
            return isReworkStalled ? "第 \(max(1, reworkCount)) 次返工久无心跳" : "运行久无心跳"
        case "stale_running_round":
            return "存在未结束的历史运行轮次"
        case "auto_mode_unchecked":
            let autoRound = attentionRound ?? execution?.failedRounds.last ?? round
            let detail = DiagnosisInfo(kind: "auto_mode_unchecked",
                                       blockedToolCount: execution?.diagnosis?.blockedToolCount,
                                       blockedTools: execution?.diagnosis?.blockedTools)
            return BoardText.diagnosisLine(detail, round: autoRound) ?? "自动审批未完成"
        default:
            if reason.hasPrefix("idle_"), reason.hasSuffix("s"), let seconds = Int(reason.dropFirst(5).dropLast()) {
                if isReworkStalled {
                    return "第 \(max(1, reworkCount)) 次返工已 \(seconds) 秒无输出"
                }
                return "已 \(seconds) 秒无输出"
            }
            if reason.hasPrefix("apply_state=") {
                switch reason.dropFirst("apply_state=".count) {
                case "applying": return "工作树回灌进行中"
                case "uncertain": return "工作树回灌状态待查"
                default: return "工作树回灌状态待查"
                }
            }
            if let translated = BoardText.translateCompositeReason(
                reason, diagnosis: execution?.diagnosis
            ) {
                return translated
            }
            if let readable = BoardText.diagnosis(reason) {
                if !isFinished && rework?.phase == .failed {
                    return "第 \(max(1, reworkCount)) 次返工异常（\(readable)）"
                }
                return readable
            }
            if !isFinished && rework?.phase == .failed {
                return "第 \(max(1, reworkCount)) 次返工异常（需要关注）"
            }
            return "需要关注"
        }
    }

    var headerNotice: (text: String, tint: Color, isAlert: Bool)? {
        let audit = effectiveAudit
        if group == "attention", let reason = formattedAttentionReason {
            if let audit, audit.level == .incomplete, status == "审计不全" {
                return (BoardText.auditSummary(audit), .orange, true)
            }
            return (reason, .orange, true)
        }
        if highRisk == true {
            return ("高风险改动 · 禁止批量归档", .orange, true)
        }
        if let audit {
            if audit.level == .incomplete || audit.level == .blocked {
                return (BoardText.auditSummary(audit), .orange, true)
            }
            if audit.level == .limited {
                return (BoardText.auditSummary(audit), .secondary, false)
            }
        }
        return nil
    }
}

// The plain button style dims the entire header while pressed.
private struct DisclosureButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
    }
}

struct PanelView: View {
    @ObservedObject var store: PanelStore
    let close: () -> Void
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private var tasks: [BoardTask] {
        guard !store.search.isEmpty else { return store.board.tasks }
        return store.board.tasks.filter { task in
            if [task.title, task.sourceCwd, task.id, task.mainSessionId ?? "", task.status, task.step].contains(where: {
                $0.localizedCaseInsensitiveContains(store.search)
            }) {
                return true
            }
            return (task.reworkCount > 0 || task.isReworkRequested)
                && "返工".localizedCaseInsensitiveContains(store.search)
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
        let now = Date()
        let visible = tasks
        let open = visible.filter { !$0.isFinished }
        let stale = open.filter { $0.isStaleOpen(now: now) }
        let freshOpen = open.filter { !$0.isStaleOpen(now: now) }
        let running = freshOpen.filter(\.isRunningNow)
        let reworkActive = freshOpen.filter(\.isInReworkCycle)
        let current = freshOpen.enumerated().sorted { lhs, rhs in
            let leftRank = lhs.element.priorityRank
            let rightRank = rhs.element.priorityRank
            return leftRank == rightRank ? lhs.offset < rhs.offset : leftRank < rightRank
        }.map(\.element)
        let history = visible.filter(\.isFinished)
        let batchArchivable = store.scope == .all ? [] : stale.filter(\.isSafeBatchFinish)
        let confirmingStaleArchive = store.confirmingFinishTarget == "__stale__"
        return VStack(spacing: 0) {
            HStack(spacing: reworkActive.isEmpty ? 14 : 10) {
                counter("进行中", count: running.count, color: .teal)
                if !reworkActive.isEmpty {
                    HStack(spacing: 4) {
                        Image(systemName: "arrow.counterclockwise")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.indigo)
                            .accessibilityHidden(true)
                        Text("返工")
                        Text("\(reworkActive.count)").bold().monospacedDigit()
                    }
                    .foregroundStyle(.indigo)
                    .fixedSize()
                    .accessibilityElement(children: .combine)
                }
                counter("待处理", count: current.filter { $0.group == "attention" }.count, color: .orange)
                Spacer(minLength: 4)
                Text("共 \(visible.count) 项").foregroundStyle(.secondary).fixedSize()
            }
            .font(.callout)
            .padding(.horizontal, 18)
            .padding(.vertical, 14)
            ScrollView {
                LazyVStack(spacing: 9) {
                    ForEach(current) { task in
                        card(task, showPlan: true, isStale: false)
                    }
                    if !stale.isEmpty {
                        HStack(spacing: 8) {
                            Button {
                                withAnimation(reduceMotion ? nil : .easeOut(duration: 0.18)) {
                                    store.toggleStaleSection()
                                }
                            } label: {
                                HStack(spacing: 5) {
                                    Image(systemName: store.staleExpanded ? "chevron.down" : "chevron.right")
                                        .font(.system(size: 9, weight: .semibold))
                                        .frame(width: 10)
                                        .accessibilityHidden(true)
                                    Text("较早未处理 · \(stale.count)").fixedSize()
                                    Rectangle().fill(.quaternary).frame(height: 1)
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(DisclosureButtonStyle())
                            .help("超过 3 天未更新的非运行任务")
                            .accessibilityValue(store.staleExpanded ? "已展开" : "已收起")
                            if !batchArchivable.isEmpty, store.board.sessionId != nil {
                                Button("归档全部") {
                                    withAnimation(reduceMotion ? nil : .easeOut(duration: 0.15)) {
                                        store.confirmingFinishTarget = confirmingStaleArchive ? nil : "__stale__"
                                    }
                                }
                                .buttonStyle(.plain)
                                .font(.caption.weight(.medium))
                                .foregroundStyle(.secondary)
                                .fixedSize()
                                .disabled(store.finishing)
                            }
                        }
                        .font(.caption.weight(.medium)).foregroundStyle(.secondary)
                        .padding(.horizontal, 4).padding(.vertical, 5)
                        if confirmingStaleArchive && !batchArchivable.isEmpty, let sid = store.board.sessionId {
                            HStack(spacing: 8) {
                                Text("结束 \(batchArchivable.count) 项较早任务？")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                Spacer(minLength: 4)
                                if store.finishing {
                                    ProgressView().controlSize(.small)
                                }
                                Button("取消") {
                                    store.confirmingFinishTarget = nil
                                }
                                .buttonStyle(.plain)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                Button("确认归档") {
                                    store.finish(taskIds: batchArchivable.map(\.id), sessionId: sid, target: "__stale__")
                                }
                                .buttonStyle(.borderedProminent)
                                .controlSize(.small)
                                .disabled(store.finishing)
                            }
                            .padding(.horizontal, 10).padding(.vertical, 7)
                            .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 8))
                            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.primary.opacity(0.08)))
                        }
                        if store.finishErrorTarget == "__stale__", let err = store.finishError {
                            Text(err.rawValue)
                                .font(.caption)
                                .foregroundStyle(.orange)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(.horizontal, 6)
                        }
                        if store.staleExpanded {
                            ForEach(stale) { task in
                                card(task, showPlan: false, isStale: true)
                            }
                        }
                    }
                    if !history.isEmpty {
                        HStack {
                            Text("已结束 · \(history.count)").fixedSize()
                            Rectangle().fill(.quaternary).frame(height: 1)
                        }
                        .font(.caption.weight(.medium)).foregroundStyle(.secondary)
                        .padding(.horizontal, 4).padding(.vertical, 5)
                        ForEach(history) { task in
                            card(task, showPlan: current.isEmpty && task.id == history.first?.id, isStale: false)
                        }
                    }
                }
                .padding(.horizontal, 12)
                .padding(.bottom, 12)
            }
        }
        .onChange(of: store.board.sessionId) { _ in
            if store.confirmingFinishTarget != nil { store.confirmingFinishTarget = nil }
        }
        .onChange(of: batchArchivable.count) { count in
            if count == 0 && store.confirmingFinishTarget == "__stale__" {
                store.confirmingFinishTarget = nil
            }
        }
    }

    private func card(_ task: BoardTask, showPlan: Bool, isStale: Bool) -> some View {
        let expandedByDefault = store.scope != .all && showPlan
            && (task.plan?.isEmpty == false || task.roundSteps?.isEmpty == false)
        let expanded = store.expansion[task.id] ?? expandedByDefault
        return TaskCard(task: task, store: store, expandedByDefault: expandedByDefault,
                        expanded: expanded, historyExpanded: store.expandedHistory.contains(task.id),
                        isStale: isStale,
                        confirmingFinish: store.confirmingFinishTarget == task.id,
                        finishing: store.finishing,
                        finishError: store.finishErrorTarget == task.id ? store.finishError : nil,
                        session: store.scope == .all ? task.mainSessionId : nil,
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
        .fixedSize()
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
    let taskId: String
    let store: PanelStore
    let columnTitle: String?
    let steps: [PlanStep]
    let rework: ReworkInfo?
    let taskGroup: String
    let taskStep: String
    let runningSec: Int?
    let runningStage: String?
    let banner: (icon: String, tint: Color, text: String)?
    let finished: Bool
    let historyExpanded: Bool
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    nonisolated static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.taskId == rhs.taskId && lhs.store === rhs.store && lhs.columnTitle == rhs.columnTitle
            && lhs.steps == rhs.steps
            && lhs.rework == rhs.rework && lhs.taskGroup == rhs.taskGroup
            && lhs.taskStep == rhs.taskStep
            && lhs.runningSec == rhs.runningSec && lhs.runningStage == rhs.runningStage
            && lhs.banner?.text == rhs.banner?.text && lhs.banner?.icon == rhs.banner?.icon
            && lhs.finished == rhs.finished && lhs.historyExpanded == rhs.historyExpanded
    }

    private var inColumn: Bool { columnTitle != nil }
    private var isRoundFlow: Bool { steps.contains { $0.role != nil } }

    private var inProgressCount: Int { steps.filter { $0.status == .inProgress }.count }
    private var attentionCount: Int { steps.filter { $0.status == .attention }.count }

    private var syncPlanRework: Bool {
        !isRoundFlow && !finished && rework?.phase == .active
            && taskGroup == "active" && inProgressCount == 1
    }

    private var customPlanSummary: String? {
        guard !isRoundFlow else { return nil }
        if !finished, let runningSec, taskStep != "-" {
            let stageText = formattedStage(runningStage) ?? "运行中"
            return "\(taskStep) · \(stageText) \(formatDuration(runningSec))"
        }
        return nil
    }

    private struct FoldPlan {
        let candidate: Int
        let foldableIndices: [Int]
        let pinnedBlockers: [Int]
        let hasRework: Bool
    }

    private var foldPlan: FoldPlan? {
        guard isRoundFlow, steps.count >= 6 else { return nil }
        let reworkIndices = steps.indices.filter { steps[$0].role == "rework" }
        let candidate = reworkIndices.last ?? (steps.count - 3)
        guard candidate >= 3 else { return nil }
        var pinned: [Int] = []
        var foldable: [Int] = []
        for index in 0..<candidate {
            if steps[index].status == .attention && steps[index].superseded != true {
                pinned.append(index)
            } else {
                foldable.append(index)
            }
        }
        guard foldable.count >= 3 else { return nil }
        return FoldPlan(candidate: candidate, foldableIndices: foldable,
                        pinnedBlockers: pinned, hasRework: !reworkIndices.isEmpty)
    }

    private func collapsedSummary(indices: [Int]) -> String {
        var reworks = 0
        var rejects = 0
        var fails = 0
        var others = 0
        for index in indices {
            let step = steps[index]
            if step.role == "rework" { reworks += 1 }
            if step.superseded == true {
                if step.outcome == "REQUEST_CHANGES" { rejects += 1 }
                else if step.outcome == "FAIL" { fails += 1 }
                else { others += 1 }
            }
        }
        var parts: [String] = []
        if reworks > 0 { parts.append("\(reworks) 次返工") }
        if rejects > 0 { parts.append("\(rejects) 次打回") }
        if fails > 0 { parts.append("\(fails) 次未通过") }
        if others > 0 { parts.append("\(others) 次异常") }
        return parts.isEmpty ? "前 \(indices.count) 轮" : "前 \(indices.count) 轮（\(parts.joined(separator: " · "))）"
    }

    private func loopDividerTint(for index: Int) -> Color {
        if finished { return .secondary }
        let nextRework = steps[(index + 1)...].firstIndex { $0.role == "rework" } ?? steps.endIndex
        let slice = steps[index..<nextRework]
        if slice.contains(where: { $0.status == .attention }) { return .orange }
        if slice.contains(where: { $0.status == .inProgress }) { return .indigo }
        return .secondary
    }

    private func loopDivider(for step: PlanStep, at index: Int) -> some View {
        let number = step.reworkIndex ?? 1
        let tint = loopDividerTint(for: index)
        var parts = ["第 \(number) 次返工"]
        if let trigger = formattedTriggerReason(step.triggerReason, round: step.triggerRound) {
            parts.append(trigger)
        }
        if let resumed = step.resumedFromRound {
            parts.append("续 R\(resumed)")
        }
        let text = parts.joined(separator: " · ")
        return HStack(spacing: 6) {
            Rectangle().fill(tint.opacity(0.32)).frame(height: 1)
            HStack(spacing: 4) {
                Image(systemName: "arrow.uturn.backward")
                    .font(.system(size: 9, weight: .semibold))
                Text(text)
                    .font(.caption2.weight(.medium))
                    .lineLimit(inColumn ? nil : 1)
                    .multilineTextAlignment(inColumn ? .center : .leading)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .foregroundStyle(tint)
            .layoutPriority(1)
            Rectangle().fill(tint.opacity(0.32)).frame(height: 1)
        }
        .padding(.vertical, 6)
        .help(text)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(text)开始")
    }

    private func timelineConnector(isConcurrent: Bool, isReworkHighlight: Bool, isCurrent: Bool) -> some View {
        HStack(spacing: 0) {
            if isConcurrent {
                Image(systemName: "plus")
                    .font(.system(size: 9, weight: .semibold))
                    .foregroundStyle(isCurrent ? Color.teal : .secondary)
                    .frame(width: 16, height: 11)
                    .accessibilityHidden(true)
            } else {
                ZStack {
                    Rectangle()
                        .fill(isReworkHighlight ? Color.indigo.opacity(0.55)
                              : (isCurrent ? Color.teal.opacity(0.55) : Color.primary.opacity(0.16)))
                        .frame(width: 1.5, height: 8)
                }
                .frame(width: 16, height: 8)
                .accessibilityHidden(true)
            }
            Spacer(minLength: 0)
        }
        .padding(.leading, inColumn ? 4 : 8)
    }

    @ViewBuilder
    private func stepRow(at index: Int, nextPending: Int?) -> some View {
        let step = steps[index]
        let current = !finished && step.status == .inProgress
        let isReworkHighlight = current && (step.role == "rework" || syncPlanRework)
        let isPlanReworkRequested = !isRoundFlow && !finished
            && rework?.phase == .requested && step.status == .attention && attentionCount == 1
        let isActiveAttention = !finished && step.status == .attention && step.superseded != true
        let isSuperseded = step.superseded == true
        let isHighlighted = isReworkHighlight || current || isActiveAttention
        let stepTint = step.resolvedTint(isReworkHighlight: isReworkHighlight, finished: finished)
        let bgColor: Color = {
            if isReworkHighlight { return Color.indigo.opacity(0.12) }
            if current { return Color.teal.opacity(0.12) }
            if isActiveAttention { return Color.orange.opacity(0.09) }
            return .clear
        }()
        let strokeColor: Color = {
            if isReworkHighlight { return Color.indigo.opacity(0.55) }
            if current { return Color.teal.opacity(0.55) }
            if isActiveAttention { return Color.orange.opacity(0.40) }
            return .clear
        }()
        let titleText: String = {
            if step.role == "verify", let total = step.commandsTotal, total > 0,
               let passed = step.commandsPassed {
                if total > 1 { return "\(step.title) · \(passed)/\(total)" }
                if passed < total { return "\(step.title) · 未过" }
            }
            return step.title
        }()
        let liveSubtitle: String? = {
            guard current, (step.stage != nil || step.durationSec != nil) else { return nil }
            let stageText = formattedStage(step.stage) ?? "运行中"
            if let dur = step.durationSec { return "\(stageText) · \(formatDuration(dur))" }
            return stageText
        }()
        let titleColor: Color = {
            if isSuperseded { return .secondary }
            if finished { return .primary.opacity(0.88) }
            return .primary
        }()
        let statusLabel = step.resolvedLabel(isNext: nextPending == index,
                                             isReworkHighlight: isReworkHighlight,
                                             isPlanReworkRequested: isPlanReworkRequested,
                                             finished: finished)
        let stepExtras: [String] = {
            var parts: [String] = []
            if let kind = step.diagnosisKind, !kind.isEmpty,
               let text = BoardText.diagnosis(kind), text != statusLabel {
                parts.append(text)
            }
            if let code = step.exitCode, code != 0 {
                parts.append("退出码 \(code)")
            }
            if let raw = step.auditLevel, !raw.isEmpty {
                let level = AuditInfo.Level(rawValue: raw) ?? .unknown
                if level == .limited || (level == .incomplete && step.issue != "audit_incomplete") {
                    parts.append(BoardText.auditLevel(level))
                }
            }
            return parts
        }()

        let checkmarkOnly = inColumn && !isRoundFlow && step.status == .completed
            && step.durationSec == nil && step.issue == nil && step.superseded != true
        let alignment: VerticalAlignment = inColumn ? .firstTextBaseline : .center
        HStack(alignment: alignment, spacing: inColumn ? 5 : 8) {
            Image(systemName: step.resolvedSymbol(isReworkHighlight: isReworkHighlight,
                                                  isPlanReworkRequested: isPlanReworkRequested))
                .foregroundStyle(stepTint)
                .frame(width: 16)
                .accessibilityLabel(statusLabel)
                .accessibilityHidden(!checkmarkOnly)
            let details = VStack(alignment: .leading, spacing: 2) {
                HStack(alignment: alignment, spacing: 5) {
                    if isRoundFlow, let round = step.round {
                        Text("R\(round)")
                            .font(.caption2.monospacedDigit())
                            .foregroundStyle(.secondary)
                            .fixedSize()
                    }
                    Text(titleText)
                        .font(.callout.weight(current ? .semibold : .regular))
                        .foregroundStyle(titleColor)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let liveSubtitle {
                    Text(liveSubtitle)
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                }
                if !stepExtras.isEmpty {
                    Text(stepExtras.joined(separator: " · "))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            let status = HStack(spacing: 5) {
                if step.status != .inProgress, let dur = step.durationSec, dur >= 1 {
                    Text(formatDuration(dur))
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                        .fixedSize()
                }
                Text(statusLabel)
                    .font(.caption.weight(isHighlighted ? .medium : .regular))
                    .foregroundStyle(step.resolvedLabelColor(stepTint: stepTint, finished: finished,
                                                               isHighlighted: isHighlighted))
                    .fixedSize(horizontal: !inColumn, vertical: true)
            }
            let inline = HStack(spacing: 8) {
                details
                Spacer(minLength: 4)
                status
            }
            if checkmarkOnly {
                details.frame(maxWidth: .infinity, alignment: .leading)
            } else if inColumn {
                ViewThatFits(in: .horizontal) {
                    inline
                    VStack(alignment: .leading, spacing: 3) {
                        details
                        status
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            } else {
                inline
            }
        }
        .padding(.leading, inColumn ? 4 : 8)
        .padding(.trailing, inColumn ? 4 : (isHighlighted ? 9 : 6))
        .padding(.vertical, isHighlighted ? 7 : 4.5)
        .background(bgColor, in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(strokeColor))
        .accessibilityElement(children: .combine)
    }

    var body: some View {
        let next = steps.firstIndex { $0.status == .pending }
        let fold = foldPlan
        let visibleIndices: [Int] = {
            guard let fold, !historyExpanded else { return Array(steps.indices) }
            return fold.pinnedBlockers + Array(fold.candidate..<steps.count)
        }()
        VStack(alignment: .leading, spacing: 0) {
            if let columnTitle {
                Text(columnTitle)
                    .font(.caption2.weight(.medium))
                    .foregroundStyle(.secondary)
                    .padding(.bottom, 8)
            }
            if let banner {
                HStack(spacing: 6) {
                    Image(systemName: banner.icon)
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(banner.tint)
                        .accessibilityHidden(true)
                    Text(banner.text)
                        .font(.caption.weight(.medium))
                        .foregroundStyle(.primary.opacity(0.9))
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 10).padding(.vertical, 6.5)
                .background(banner.tint.opacity(0.10), in: RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(banner.tint.opacity(0.28)))
                .padding(.bottom, 8)
                .accessibilityElement(children: .combine)
            }
            if let summary = customPlanSummary {
                Text(summary)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(inColumn ? nil : 1)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, 6)
                    .padding(.bottom, 6)
            }
            if let fold {
                Button {
                    withAnimation(reduceMotion ? nil : .easeOut(duration: 0.18)) {
                        store.toggleHistory(taskId)
                    }
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: historyExpanded ? "chevron.down" : "chevron.right")
                            .font(.system(size: 10, weight: .semibold))
                            .foregroundStyle(.secondary)
                            .frame(width: 14)
                            .accessibilityHidden(true)
                        Text(historyExpanded
                             ? "收起前 \(fold.foldableIndices.count) 轮"
                             : collapsedSummary(indices: fold.foldableIndices))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(inColumn ? nil : 1)
                            .multilineTextAlignment(.leading)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: 4)
                        if !historyExpanded {
                            Text("展开")
                                .font(.caption2.weight(.medium))
                                .foregroundStyle(.secondary)
                                .fixedSize()
                        }
                    }
                    .padding(.horizontal, 8).padding(.vertical, 5.5)
                    .background(Color.primary.opacity(0.03), in: RoundedRectangle(cornerRadius: 7))
                    .overlay(RoundedRectangle(cornerRadius: 7).stroke(Color.primary.opacity(0.07)))
                    .contentShape(Rectangle())
                }
                .buttonStyle(DisclosureButtonStyle())
                .padding(.bottom, historyExpanded ? 6 : 4)
                .accessibilityValue(historyExpanded ? "已展开" : "已收起")
                if historyExpanded && fold.hasRework && steps.first?.role != "rework" {
                    Text("首轮")
                        .font(.caption2.weight(.medium))
                        .foregroundStyle(.secondary)
                        .padding(.leading, 8)
                        .padding(.bottom, 2)
                }
            }
            ForEach(Array(visibleIndices.enumerated()), id: \.element) { offset, index in
                let step = steps[index]
                let current = !finished && step.status == .inProgress
                let isReworkHighlight = current && (step.role == "rework" || syncPlanRework)
                if isRoundFlow && step.role == "rework" && index > 0 {
                    loopDivider(for: step, at: index)
                } else if offset > 0 {
                    let prevIndex = visibleIndices[offset - 1]
                    let concurrent = !isRoundFlow && current && steps[prevIndex].status == .inProgress
                    timelineConnector(isConcurrent: concurrent,
                                      isReworkHighlight: isReworkHighlight,
                                      isCurrent: current)
                }
                stepRow(at: index, nextPending: next)
            }
        }
    }
}

private extension PlanStep {
    func resolvedSymbol(isReworkHighlight: Bool, isPlanReworkRequested: Bool) -> String {
        if isReworkHighlight { return "arrow.counterclockwise.circle.fill" }
        if status == .inProgress { return "record.circle" }
        if superseded == true {
            return outcome == "REQUEST_CHANGES" ? "arrow.uturn.backward.circle" : "xmark.circle"
        }
        if issue == "unexpected_edits" {
            return "exclamationmark.triangle.fill"
        }
        if status == .attention {
            if isPlanReworkRequested || outcome == "REQUEST_CHANGES" {
                return "arrow.uturn.backward.circle.fill"
            }
            if roundStatus == "timeout" { return "clock.badge.exclamationmark" }
            if role == "verify" && outcome == "FAIL" { return "xmark.circle.fill" }
            return "exclamationmark.triangle.fill"
        }
        switch status {
        case .completed: return "checkmark.circle.fill"
        case .inProgress: return "record.circle"
        case .pending: return "circle.dashed"
        case .attention: return "exclamationmark.triangle.fill"
        case .stopped: return "minus.circle"
        case .unknown: return "questionmark.circle"
        }
    }

    func resolvedTint(isReworkHighlight: Bool, finished: Bool) -> Color {
        if isReworkHighlight { return .indigo }
        if superseded == true { return .secondary }
        if status == .completed && role != "verify" && role != "review" { return .secondary }
        if finished {
            switch status {
            case .completed: return .green.opacity(0.65)
            case .attention: return .orange.opacity(0.75)
            default: return .secondary
            }
        }
        switch status {
        case .completed: return .green
        case .inProgress: return .teal
        case .pending, .stopped, .unknown: return .secondary
        case .attention: return .orange
        }
    }

    func resolvedLabelColor(stepTint: Color, finished: Bool, isHighlighted: Bool) -> Color {
        if isHighlighted { return stepTint }
        if finished { return .secondary }
        if superseded == true { return .secondary }
        return status == .completed ? .secondary : stepTint
    }

    func resolvedLabel(isNext: Bool, isReworkHighlight: Bool,
                       isPlanReworkRequested: Bool, finished: Bool) -> String {
        if isReworkHighlight { return "返工中" }
        if status == .inProgress { return "进行中" }
        if superseded == true {
            switch roundStatus {
            case "timeout": return "曾超时"
            case "interrupted": return "曾中断"
            case "failed": return "曾失败"
            default: break
            }
            switch outcome {
            case "REQUEST_CHANGES": return "已打回"
            case "BLOCKED": return "曾受阻"
            case "FAIL": return "曾未通过"
            default: return "曾出错"
            }
        }
        if issue == "unexpected_edits" {
            return "只读改动"
        }
        if status == .attention {
            if isPlanReworkRequested { return "待返工" }
            switch roundStatus {
            case "timeout": return "已超时"
            case "interrupted": return "已中断"
            case "failed": return "执行失败"
            default: break
            }
            if stalled == true { return "已卡顿" }
            if outcome == "REQUEST_CHANGES" { return finished ? "未通过" : "打回修改" }
            if outcome == "FAIL" {
                return (role == "work" || role == "rework") ? "执行失败" : "未通过"
            }
            if outcome == "BLOCKED" { return "受阻" }
            if outcome == "ERROR" { return "出错" }
            if let issue { return BoardText.diagnosis(issue) ?? "待处理" }
            return "待处理"
        }
        switch status {
        case .completed:
            return (role == "verify" || role == "review") ? "通过" : "已完成"
        case .inProgress: return "进行中"
        case .pending: return isNext ? "下一步" : "待办"
        case .attention: return "待处理"
        case .stopped: return "未完成"
        case .unknown: return "未知"
        }
    }
}

private struct TaskCard: View, Equatable {
    let task: BoardTask
    let store: PanelStore
    let expandedByDefault: Bool
    let expanded: Bool
    let historyExpanded: Bool
    let isStale: Bool
    let confirmingFinish: Bool
    let finishing: Bool
    let finishError: PanelError?
    let session: String?
    let binding: Bool
    let bindingError: PanelError?
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    nonisolated static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.task == rhs.task && lhs.store === rhs.store && lhs.expandedByDefault == rhs.expandedByDefault
            && lhs.expanded == rhs.expanded && lhs.historyExpanded == rhs.historyExpanded
            && lhs.isStale == rhs.isStale && lhs.confirmingFinish == rhs.confirmingFinish
            && lhs.finishing == rhs.finishing && lhs.finishError == rhs.finishError
            && lhs.session == rhs.session && lhs.binding == rhs.binding && lhs.bindingError == rhs.bindingError
    }

    private var tint: Color {
        if task.isReworkRunning || task.isReworkAwaitingCheck { return .indigo }
        switch task.group {
        case "active": return .teal
        case "attention": return task.isFinished ? .orange.opacity(0.8) : .orange
        case "passed": return task.isFinished ? .green.opacity(0.8) : .green
        default: return .secondary
        }
    }

    private var accentStripeColor: Color? {
        if task.isReworkRunning { return .indigo }
        if task.isReworkAwaitingCheck { return .indigo.opacity(0.55) }
        if !task.isFinished && task.group == "attention" { return .orange }
        return nil
    }

    private var borderColor: Color {
        if task.isReworkRunning { return .indigo.opacity(0.32) }
        if task.isReworkAwaitingCheck { return .indigo.opacity(0.22) }
        if !task.isFinished && task.group == "attention" { return .orange.opacity(0.28) }
        return .primary.opacity(0.065)
    }

    private var statusBadge: some View {
        let icon: String?
        let label: String
        let outlined: Bool
        if task.isReworkRunning {
            icon = "arrow.counterclockwise"
            label = task.reworkCount >= 2 ? "返工 #\(task.reworkCount)" : task.status
            outlined = false
        } else if task.isReworkAwaitingCheck {
            icon = "arrow.counterclockwise"
            label = "已返工"
            outlined = true
        } else if task.isReworkRequested {
            icon = "arrow.uturn.backward"
            label = task.status
            outlined = false
        } else if task.group == "attention" {
            icon = "exclamationmark.triangle.fill"
            label = task.status
            outlined = false
        } else {
            icon = nil
            label = task.status
            outlined = false
        }
        return HStack(spacing: 4) {
            if let icon {
                Image(systemName: icon)
                    .font(.system(size: 10, weight: .semibold))
                    .accessibilityHidden(true)
            }
            Text(label)
        }
        .font(.caption.weight(.medium))
        .foregroundStyle(tint)
        .padding(.horizontal, 7).padding(.vertical, 3)
        .background(tint.opacity(outlined ? 0.08 : 0.12), in: Capsule())
        .overlay(Capsule().stroke(outlined ? tint.opacity(0.42) : .clear))
        .fixedSize()
    }

    private var canExpand: Bool {
        task.plan?.isEmpty == false || task.roundSteps?.isEmpty == false
            || task.audit != nil || task.execution != nil || task.manualNote != nil
            || session != nil || (isStale && task.canFinishFromPanel)
    }

    private var reworkCountColor: Color {
        if task.isFinished || task.group == "passed" { return .secondary }
        return task.reworkCount >= 2 ? .orange : .indigo
    }

    private var hasFlow: Bool { !primarySteps.isEmpty }

    private var primarySteps: [PlanStep] {
        if let plan = task.plan, !plan.isEmpty { return plan }
        return task.roundSteps ?? []
    }

    private var isCustomPlan: Bool {
        guard let plan = task.plan, !plan.isEmpty else { return false }
        return !plan.contains { $0.role != nil }
    }

    private var showsSummary: Bool {
        (task.round ?? 0) > 0 || task.execution != nil || task.audit != nil
            || task.roundSteps?.isEmpty == false || task.hasAcceptanceData || task.manualNote != nil
    }

    private var executionSummary: String {
        var parts: [String] = []
        if let execution = task.execution {
            parts.append(execution.workerRounds > 0 ? "共 \(execution.workerRounds) 轮" : "无执行记录")
            if !execution.failedRounds.isEmpty {
                parts.append("失败轮次 " + execution.failedRounds.map { "R\($0)" }.joined(separator: "、"))
            }
            if let exitCode = execution.exitCode {
                parts.append("最近退出码 \(exitCode)")
            }
            if let diagnosis = execution.diagnosis, let line = BoardText.diagnosisLine(diagnosis) {
                parts.append(line)
            }
        } else if let round = task.round, round > 0 {
            parts.append("轮数 \(round)")
        }
        return parts.isEmpty ? "无执行记录" : parts.joined(separator: " · ")
    }

    private var acceptanceSummary: String {
        var parts: [String] = []
        if let v = BoardText.checkResult(task.verify) { parts.append("验证 \(v)") }
        if let r = BoardText.checkResult(task.review) { parts.append("复核 \(r)") }
        if let f = BoardText.checkResult(task.finalization) { parts.append("终审 \(f)") }
        return parts.isEmpty ? "无验收记录" : parts.joined(separator: " · ")
    }

    private func summaryRow(_ label: String, _ value: String, tint: Color) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(label)
                .font(.caption.weight(.medium))
                .foregroundStyle(.secondary)
                .frame(width: 52, alignment: .leading)
            Text(value)
                .font(.caption)
                .foregroundStyle(tint)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
    }

    private var summaryBlock: some View {
        VStack(alignment: .leading, spacing: 4) {
            summaryRow("执行", executionSummary, tint: .primary.opacity(0.82))
            if let audit = task.effectiveAudit {
                let alert = audit.level == .incomplete || audit.level == .blocked
                summaryRow("文件审计", BoardText.auditSummary(audit, includeRounds: true, showLabel: false),
                           tint: alert ? .orange : .secondary)
            }
            summaryRow("验收", acceptanceSummary, tint: .primary.opacity(0.82))
            if let note = task.manualNote {
                summaryRow("业务核验", BoardText.manualNoteSummary(note), tint: .secondary)
            }
        }
    }

    private func flow(_ steps: [PlanStep], columnTitle: String? = nil, showBanner: Bool = true) -> some View {
        TaskFlow(taskId: task.id, store: store, columnTitle: columnTitle, steps: steps, rework: task.rework,
                 taskGroup: task.group, taskStep: task.step,
                 runningSec: task.runningSec, runningStage: task.runningStage,
                 banner: showBanner ? task.flowBannerContent : nil, finished: task.isFinished,
                 historyExpanded: historyExpanded)
            .equatable()
    }

    private var header: some View {
        let banner = task.flowBannerContent
        let repeatsSummary = (task.status == "审计不全" && task.effectiveAudit != nil)
            || (task.execution?.diagnosis != nil && task.execution?.diagnosis?.kind == task.attentionReason)
        let repeatsBanner = banner != nil && (task.rework?.phase == .requested || task.isStalled)
        let hideHeaderReason = expanded && (repeatsSummary || repeatsBanner)
        return VStack(alignment: .leading, spacing: 9) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(task.title)
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(task.isFinished ? Color.primary.opacity(0.9) : Color.primary)
                    .multilineTextAlignment(.leading)
                    .lineLimit(expanded || !canExpand ? nil : 2)
                    .minimumScaleFactor(0.9)
                Spacer(minLength: 0)
                statusBadge
            }
            HStack(spacing: 6) {
                Text(task.repository).truncationMode(.middle).help(task.sourceCwd)
                if task.isRunningNow && task.group != "active" {
                    Text("·")
                    HStack(spacing: 3) {
                        Circle().fill(Color.teal).frame(width: 5, height: 5)
                        Text("运行中")
                    }
                    .foregroundStyle(.teal)
                    .layoutPriority(1)
                    .accessibilityElement(children: .combine)
                }
                if task.reworkCount > 0 {
                    Text("·")
                    HStack(spacing: 2) {
                        Image(systemName: "arrow.counterclockwise")
                            .font(.system(size: 9, weight: .semibold))
                            .accessibilityHidden(true)
                        Text("\(task.reworkCount)").monospacedDigit()
                    }
                    .foregroundStyle(reworkCountColor)
                    .layoutPriority(1)
                    .help(task.reworkCount >= 2
                          ? "已返工 \(task.reworkCount) 次（达两轮仍未通过建议主会话介入）"
                          : "已返工 \(task.reworkCount) 次")
                    .accessibilityElement(children: .ignore)
                    .accessibilityLabel("返工 \(task.reworkCount) 次")
                }
                if let steps = task.plan, !steps.isEmpty {
                    Text("·")
                    if task.isRoundFlowTask {
                        Text("\(task.round ?? steps.count) 轮").monospacedDigit().layoutPriority(1)
                    } else {
                        Text("计划 \(steps.lazy.filter { $0.status == .completed }.count)/\(steps.count)")
                            .monospacedDigit().layoutPriority(1)
                        let rounds = task.roundSteps?.count ?? task.round ?? 0
                        if rounds > 0 {
                            Text("·")
                            Text("\(rounds) 轮").monospacedDigit().layoutPriority(1)
                        }
                    }
                } else if let roundSteps = task.roundSteps, !roundSteps.isEmpty {
                    Text("·")
                    Text("\(task.round ?? roundSteps.count) 轮").monospacedDigit().layoutPriority(1)
                } else if task.step != "-" {
                    Text("·")
                    Text(task.step).layoutPriority(1)
                }
                Spacer(minLength: 0)
                Text(task.age).fixedSize()
                if canExpand {
                    Image(systemName: "chevron.down").font(.caption2)
                        .rotationEffect(.degrees(expanded ? 180 : 0))
                        .accessibilityHidden(true)
                }
            }
            .font(.caption).foregroundStyle(.secondary).lineLimit(1)
            if let notice = task.headerNotice, !(notice.isAlert ? hideHeaderReason : expanded) {
                HStack(spacing: 5) {
                    Circle().fill(notice.tint.opacity(task.isFinished ? 0.7 : 1))
                        .frame(width: 5, height: 5)
                        .accessibilityHidden(true)
                    Text(notice.text)
                        .font(.caption)
                        .foregroundStyle(notice.isAlert ? Color.primary.opacity(0.85) : Color.secondary)
                        .lineLimit(2).fixedSize(horizontal: false, vertical: true)
                }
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
                .buttonStyle(DisclosureButtonStyle())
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
            if expanded && showsSummary {
                Divider()
                summaryBlock
            }
            if expanded && hasFlow {
                Divider()
                if isCustomPlan, let plan = task.plan, let rounds = task.roundSteps, !rounds.isEmpty {
                    HStack(alignment: .top, spacing: 10) {
                        flow(plan, columnTitle: "计划", showBanner: false)
                            .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
                        Divider()
                        flow(rounds, columnTitle: "实际轮次")
                            .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
                    }
                } else {
                    flow(primarySteps)
                }
            }
            if expanded && task.canFinishFromPanel, let sid = task.mainSessionId {
                if !showsSummary && !hasFlow && session == nil {
                    Divider()
                }
                if confirmingFinish {
                    HStack(spacing: 8) {
                        Text(task.worktreeActive == true ? "仅结束编排，保留未清理工作树？" : "结束编排并移入已结束？")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: 4)
                        if finishing {
                            ProgressView().controlSize(.small)
                        }
                        Button("取消") {
                            store.confirmingFinishTarget = nil
                        }
                        .buttonStyle(.plain)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        Button("确认结束") {
                            store.finish(taskIds: [task.id], sessionId: sid, target: task.id)
                        }
                        .buttonStyle(.borderedProminent)
                        .controlSize(.small)
                        .disabled(finishing)
                    }
                    .padding(.top, 2)
                } else {
                    HStack {
                        Spacer(minLength: 0)
                        Button {
                            withAnimation(reduceMotion ? nil : .easeOut(duration: 0.15)) {
                                store.confirmingFinishTarget = task.id
                            }
                        } label: {
                            Label("结束编排", systemImage: "archivebox")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                        .disabled(finishing)
                    }
                    .padding(.top, 2)
                }
                if let finishError {
                    Text(finishError.rawValue)
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .padding(14)
        .background(.background.opacity(task.isFinished ? 0.58 : 0.72),
                    in: RoundedRectangle(cornerRadius: 12))
        .overlay(alignment: .leading) {
            if let accentStripeColor {
                Rectangle()
                    .fill(accentStripeColor)
                    .frame(width: 3)
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(borderColor))
    }
}
