import AppKit

@main
@MainActor
final class Standalone: NSObject, NSApplicationDelegate {
    private let tasks = DispatchPanel()

    static func main() {
        let app = NSApplication.shared
        let delegate = Standalone()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        withExtendedLifetime(delegate) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        tasks.show()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }
}
