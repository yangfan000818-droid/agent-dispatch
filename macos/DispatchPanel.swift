import AppKit
import SwiftUI

@MainActor
final class DispatchPanel: NSObject, NSWindowDelegate {
    private let store = PanelStore()
    private var clickMonitors: [Any] = []
    private let panel = NSPanel(
        contentRect: NSRect(x: 0, y: 0, width: 386, height: 540),
        styleMask: [.titled, .closable, .fullSizeContentView, .nonactivatingPanel, .resizable],
        backing: .buffered, defer: false
    )

    override init() {
        super.init()
        store.onPaneChange = { [weak self] in self?.close() }
        panel.delegate = self
        panel.title = "Agent Dispatch"
        panel.titleVisibility = .hidden
        panel.titlebarAppearsTransparent = true
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.isMovableByWindowBackground = true
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.minSize = NSSize(width: 350, height: 300)
        if let screen = NSScreen.main?.visibleFrame {
            panel.setFrameTopLeftPoint(NSPoint(x: screen.maxX - panel.frame.width - 18, y: screen.maxY - 18))
        }
        panel.setFrameAutosaveName("DispatchPanel")
        for button in [NSWindow.ButtonType.closeButton, .miniaturizeButton, .zoomButton] {
            panel.standardWindowButton(button)?.isHidden = true
        }
        let view = NSHostingView(rootView: PanelView(store: store) { [weak self] in self?.close() })
        view.sizingOptions = []
        if #available(macOS 13.3, *) { view.safeAreaRegions = [] }
        // A hosting view used as the window's content view resets AppKit's size limits.
        if let content = panel.contentView {
            view.frame = content.bounds
            view.autoresizingMask = [.width, .height]
            content.addSubview(view)
        }
    }

    func windowWillClose(_ notification: Notification) {
        NSWorkspace.shared.notificationCenter.removeObserver(self)
        for monitor in clickMonitors { NSEvent.removeMonitor(monitor) }
        clickMonitors.removeAll()
        if let toolbar = panel.parent {
            // Hide the child while it still belongs to the outgoing Space.
            panel.orderOut(nil)
            toolbar.removeChildWindow(panel)
        }
        store.stop()
    }

    func close() {
        panel.close()
    }

    func toggle(below toolbar: NSPanel) {
        if panel.parent === toolbar {
            close()
            return
        }
        guard let area = toolbar.screen?.visibleFrame else { return }
        // A detached all-Spaces panel can flash on the incoming desktop during close.
        panel.collectionBehavior = toolbar.collectionBehavior
        panel.animationBehavior = .none
        toolbar.addChildWindow(panel, ordered: .above)
        position(below: toolbar, in: area)
        show()
    }

    // Stage Manager can shift a child window when the toolbar comes back on screen.
    func windowDidChangeOcclusionState(_ notification: Notification) {
        guard panel.occlusionState.contains(.visible), let toolbar = panel.parent,
              let area = toolbar.screen?.visibleFrame else { return }
        position(below: toolbar, in: area)
    }

    private func position(below toolbar: NSWindow, in area: NSRect) {
        let top = toolbar.frame.minY - 7
        let width = min(panel.frame.width, area.width)
        let height = min(panel.frame.height, max(panel.minSize.height, top - area.minY))
        let x = min(max(area.minX, toolbar.frame.maxX - width), area.maxX - width)
        let y = max(area.minY, top - height)
        let target = NSRect(x: x, y: y, width: width, height: height)
        if panel.frame != target { panel.setFrame(target, display: false) }
    }

    func show() {
        if clickMonitors.isEmpty {
            monitorOutsideClicks()
            for name in [NSWorkspace.activeSpaceDidChangeNotification, NSWorkspace.didActivateApplicationNotification] {
                NSWorkspace.shared.notificationCenter.addObserver(
                    self, selector: #selector(workspaceChanged(_:)), name: name, object: nil)
            }
        }
        panel.orderFrontRegardless()
        store.start()
    }

    @objc private func workspaceChanged(_ notification: Notification) {
        if let app = notification.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
           app.processIdentifier == getpid() || app.bundleIdentifier == "com.mitchellh.ghostty" { return }
        close()
    }

    private func monitorOutsideClicks() {
        let clicks: NSEvent.EventTypeMask = [.leftMouseDown, .rightMouseDown, .otherMouseDown]
        // Ghostty and other apps receive their clicks in a separate process.
        if let monitor = NSEvent.addGlobalMonitorForEvents(matching: clicks, handler: { [weak self] _ in
            self?.close()
        }) {
            clickMonitors.append(monitor)
        }

        // Within GSToolbar only the toolbar is outside. The opening button toggles on mouse-up.
        guard let toolbar = panel.parent else { return }
        let trigger = NSApp.currentEvent.flatMap { event in
            event.window === toolbar ? toolbar.contentView?.hitTest(event.locationInWindow) : nil
        }
        if let monitor = NSEvent.addLocalMonitorForEvents(matching: clicks, handler: {
            [weak self, weak toolbar, weak trigger] event in
            guard let toolbar, event.window === toolbar else { return event }
            if event.type == .leftMouseDown, let trigger,
               toolbar.contentView?.hitTest(event.locationInWindow) === trigger { return event }
            self?.close()
            return event
        }) {
            clickMonitors.append(monitor)
        }
    }
}
