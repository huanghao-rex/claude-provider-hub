import AppKit
import SwiftUI

final class FloatingDialPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}

final class ClhubAppDelegate: NSObject, NSApplicationDelegate {
    private var panel: FloatingDialPanel?
    private var statusItem: NSStatusItem?
    private let viewModel = DialViewModel()
    private var scrollMonitor: Any?
    private var keyMonitor: Any?
    private var suppressResignDismiss = false
    private var lastShowDate: Date = .distantPast

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        setupEditMenu()
        setupMenuBarItem()
        setupFloatingPanel()
        installEventMonitors()
        showDial()
    }

    /// Ensure standard Cmd+V / Cmd+C / Cmd+X / Cmd+A / Cmd+Z work inside SecureField/TextField in borderless NSPanel.
    private func setupEditMenu() {
        let mainMenu = NSMenu()

        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "隐藏 clhub", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "退出 clhub", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)

        NSApp.mainMenu = mainMenu
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showDial()
        return true
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard let url = urls.first(where: { $0.scheme?.lowercased() == "clhub" }) else { return }
        showDial()
        viewModel.handleActivationURL(url)
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        if panel?.isVisible != true {
            showDial()
        }
    }

    func applicationDidResignActive(_ notification: Notification) {
        guard !suppressResignDismiss else { return }
        // Ignore transient focus flicker within 0.45s of summoning the dial
        if Date().timeIntervalSince(lastShowDate) < 0.45 { return }
        hideDial()
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let m = scrollMonitor { NSEvent.removeMonitor(m) }
        if let m = keyMonitor { NSEvent.removeMonitor(m) }
    }

    private func setupMenuBarItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let button = item.button {
            if let symbol = NSImage(systemSymbolName: "arrow.triangle.merge", accessibilityDescription: "clhub") {
                symbol.isTemplate = true
                button.image = symbol
            } else {
                button.title = "cl"
            }
            button.action = #selector(toggleDialFromMenuBar)
            button.target = self
            button.toolTip = "clhub · 呼出模型轮盘"
        }
        self.statusItem = item
    }

    @objc private func toggleDialFromMenuBar() {
        if panel?.isVisible == true && NSApp.isActive {
            hideDial()
        } else {
            showDial()
        }
    }

    private func setupFloatingPanel() {
        viewModel.onDismiss = { [weak self] in
            self?.hideDial()
        }

        let rootView = ClhubLivingDialView(
            vm: viewModel,
            onSuppressAutoDismiss: { [weak self] suppress in
                self?.suppressResignDismiss = suppress
            }
        )
        // faber-allow: chrome-native Borderless transparent floating radial dial NSPanel requires NSHostingView
        let hosting = NSHostingView(rootView: rootView)
        hosting.frame = NSRect(x: 0, y: 0, width: 650, height: 500)

        let p = FloatingDialPanel(
            contentRect: NSRect(x: 0, y: 0, width: 650, height: 500),
            styleMask: [.borderless, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        p.isOpaque = false
        p.backgroundColor = .clear
        p.appearance = NSAppearance(named: .darkAqua)
        p.hasShadow = false
        p.hidesOnDeactivate = false
        p.level = .floating
        p.isMovableByWindowBackground = true
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        p.contentView = hosting
        self.panel = p
    }

    private func installEventMonitors() {
        scrollMonitor = NSEvent.addLocalMonitorForEvents(matching: .scrollWheel) { [weak self] event in
            guard let self = self, self.panel?.isVisible == true else { return event }
            // Do not hijack scrolling while config sheet is open
            if self.viewModel.configProvider != nil { return event }
            let dy = event.hasPreciseScrollingDeltas ? event.scrollingDeltaY : event.scrollingDeltaY * 6.0
            if abs(dy) > 0.01 {
                DispatchQueue.main.async {
                    self.viewModel.handleScroll(deltaY: dy)
                }
            }
            return nil
        }

        keyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            guard let self = self, self.panel?.isVisible == true else { return event }
            // Let text typing & Cmd+V paste go straight to SecureField/TextField when config card is open
            if self.viewModel.configProvider != nil {
                if event.keyCode == 53 { // ESC closes config sheet
                    self.viewModel.closeConfigSheet()
                    return nil
                }
                return event
            }
            switch event.keyCode {
            case 53: // ESC
                self.hideDial()
                return nil
            case 126: // Up arrow
                self.viewModel.step(by: -1)
                return nil
            case 125: // Down arrow
                self.viewModel.step(by: 1)
                return nil
            case 36, 76, 49: // Return / Enter / Space
                self.viewModel.launchFocused()
                return nil
            default:
                return event
            }
        }
    }

    func showDial() {
        lastShowDate = Date()
        // If user just clicked "去官网拿 Key ↗" and switched back from browser, keep the config sheet open!
        if viewModel.openedExternalPortal {
            viewModel.openedExternalPortal = false
            viewModel.refreshProvidersAsync()
        } else {
            viewModel.configProvider = nil
            viewModel.reloadProviders()
        }
        viewModel.isBreathing = false
        guard let p = panel else { return }
        if let screen = NSScreen.main ?? NSScreen.screens.first {
            let vf = screen.visibleFrame
            let x = vf.midX - p.frame.width / 2.0
            let y = vf.midY - p.frame.height / 2.0
            p.setFrameOrigin(NSPoint(x: x, y: y))
        }
        p.alphaValue = 0.0
        p.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.18
            p.animator().alphaValue = 1.0
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.04) {
            withAnimation(.spring(response: 0.38, dampingFraction: 0.76)) {
                self.viewModel.isBreathing = true
            }
        }
    }

    func hideDial() {
        guard let p = panel, p.isVisible else { return }
        viewModel.hoveredIndex = nil
        p.orderOut(nil)
    }
}

@main
struct ClhubDialLauncherMain {
    private static var retainedDelegate: ClhubAppDelegate?

    static func main() {
        let app = NSApplication.shared
        let delegate = ClhubAppDelegate()
        retainedDelegate = delegate
        app.delegate = delegate
        app.run()
    }
}
