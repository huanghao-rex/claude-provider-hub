import AppKit
import SwiftUI

final class DialViewModel: ObservableObject {
    @Published var providers: [ProviderGateway] = []
    @Published var prerequisites: PrerequisiteStatus = ClhubService.checkPrerequisites()
    @Published var wheelPosition: Double = 0.0
    @Published var hoveredIndex: Int? = nil
    @Published var livePointerAngle: Double? = nil
    @Published var workingDir: String
    @Published var launchingProviderId: String? = nil
    @Published var isBreathing: Bool = false

    // Beginner-proof Config / Setup Sheet state
    @Published var configProvider: ProviderGateway? = nil
    @Published var selectedPresetId: String = ""
    @Published var apiKeyInput: String = ""
    @Published var showRawKey: Bool = false
    @Published var isVerifyingKey: Bool = false
    @Published var keyInfoMessage: String? = nil
    @Published var keyWarningMessage: String? = nil
    @Published var keyErrorMessage: String? = nil
    @Published var suggestedSwitchPreset: EndpointPreset? = nil
    @Published var billingHintURL: String? = nil
    @Published var allowSkipVerifySave: Bool = false
    @Published var setupStatusMessage: String? = nil
    @Published var activationBannerMessage: String? = nil

    /// Set to true when user clicks "去官网拿 Key ↗" so returning from browser keeps the card open!
    var openedExternalPortal: Bool = false

    private var snapWorkItem: DispatchWorkItem?
    private var lastDetentIndex: Int = 0
    private let workingDirKey = "clhub.dial.workingDir"
    private let lastProviderKey = "clhub.dial.lastProviderId"

    var onDismiss: (() -> Void)?

    init() {
        let savedDir = UserDefaults.standard.string(forKey: workingDirKey)
        let defaultDir = FileManager.default.homeDirectoryForCurrentUser.path
        self.workingDir = (savedDir != nil && FileManager.default.fileExists(atPath: savedDir!)) ? savedDir! : defaultDir
        // Instant 0.5ms load so window opens immediately, then refresh live CLI + Ollama status async
        applyLoadedProviders(ClhubService.loadProvidersFast(), resetWheel: true)
        refreshProvidersAsync()
    }

    func refreshProvidersAsync(completion: (() -> Void)? = nil) {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let prereqs = ClhubService.checkPrerequisites()
            let loaded = ClhubService.loadProvidersLive()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.prerequisites = prereqs
                if !loaded.isEmpty {
                    let keepId = self.configProvider?.id ?? self.focusedProvider?.id
                    self.applyLoadedProviders(loaded, resetWheel: false, preserveId: keepId)
                    if let openId = self.configProvider?.id,
                       let updated = loaded.first(where: { $0.id == openId }) {
                        self.configProvider = updated
                    }
                }
                completion?()
            }
        }
    }

    func reloadProviders() {
        applyLoadedProviders(ClhubService.loadProvidersFast(), resetWheel: false, preserveId: focusedProvider?.id)
        refreshProvidersAsync()
    }

    private func applyLoadedProviders(_ loaded: [ProviderGateway], resetWheel: Bool, preserveId: String? = nil) {
        self.providers = loaded
        guard !loaded.isEmpty else { return }
        if let pid = preserveId, let idx = loaded.firstIndex(where: { $0.id == pid }) {
            wheelPosition = Double(idx)
            lastDetentIndex = idx
        } else if resetWheel {
            if let lastId = UserDefaults.standard.string(forKey: lastProviderKey),
               let idx = loaded.firstIndex(where: { $0.id == lastId }) {
                wheelPosition = Double(idx)
                lastDetentIndex = idx
            } else {
                wheelPosition = 0
                lastDetentIndex = 0
            }
        }
    }

    var count: Int { max(providers.count, 1) }

    func normalizedIndex(_ raw: Int) -> Int {
        guard !providers.isEmpty else { return 0 }
        let m = raw % providers.count
        return m >= 0 ? m : m + providers.count
    }

    var focusedIndex: Int {
        normalizedIndex(Int(round(wheelPosition)))
    }

    var focusedProvider: ProviderGateway? {
        guard !providers.isEmpty else { return nil }
        return providers[focusedIndex]
    }

    var activeSelectedPreset: EndpointPreset? {
        guard let p = configProvider else { return nil }
        if let found = p.presets.first(where: { $0.id == selectedPresetId }) {
            return found
        }
        return p.activePreset ?? p.presets.first
    }

    /// Signed shortest circular distance of provider `index` from current `wheelPosition` (-N/2 ... +N/2).
    func circularDelta(for index: Int) -> Double {
        guard !providers.isEmpty else { return 0 }
        let n = Double(providers.count)
        var d = Double(index) - wheelPosition
        d = d.truncatingRemainder(dividingBy: n)
        if d > n / 2.0 { d -= n }
        if d < -n / 2.0 { d += n }
        return d
    }

    /// Target angle (in degrees) for the living clhub arrow.
    var arrowAngleDegrees: Double {
        if let hov = hoveredIndex {
            let delta = circularDelta(for: hov)
            if abs(delta) <= 1.45 {
                return delta * 28.0
            }
        }
        if let live = livePointerAngle {
            return live
        }
        return 0.0
    }

    func step(by delta: Int) {
        guard !providers.isEmpty, configProvider == nil else { return }
        snapWorkItem?.cancel()
        withAnimation(.interpolatingSpring(stiffness: 260, damping: 24)) {
            wheelPosition = round(wheelPosition) + Double(delta)
        }
        fireDetentHapticIfChanged()
    }

    func handleScroll(deltaY: CGFloat) {
        guard !providers.isEmpty, configProvider == nil else { return }
        let sensitivity: Double = 0.032
        wheelPosition -= Double(deltaY) * sensitivity
        fireDetentHapticIfChanged()

        snapWorkItem?.cancel()
        let item = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            withAnimation(.interpolatingSpring(stiffness: 280, damping: 26)) {
                self.wheelPosition = round(self.wheelPosition)
            }
        }
        snapWorkItem = item
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.11, execute: item)
    }

    private func fireDetentHapticIfChanged() {
        let cur = focusedIndex
        if cur != lastDetentIndex {
            lastDetentIndex = cur
            NSHapticFeedbackManager.defaultPerformer.perform(.alignment, performanceTime: .now)
        }
    }

    func selectOrLaunch(index: Int) {
        guard providers.indices.contains(index) else { return }
        let provider = providers[index]
        let delta = circularDelta(for: index)

        if abs(delta) > 0.35 {
            withAnimation(.interpolatingSpring(stiffness: 260, damping: 24)) {
                wheelPosition += delta
            }
            fireDetentHapticIfChanged()
        }

        switch provider.readiness {
        case .ready:
            triggerLaunch(provider)
        case .needsKey, .needsSetup:
            openConfigSheet(for: provider)
        }
    }

    func openConfigSheet(for provider: ProviderGateway) {
        let defaultId = provider.activePresetId
            ?? ClhubService.catalog[provider.id]?.defaultPresetId
            ?? provider.presets.first?.id
            ?? ""
        selectedPresetId = defaultId
        apiKeyInput = ""
        showRawKey = false
        isVerifyingKey = false
        clearKeyFeedback()
        setupStatusMessage = nil
        openedExternalPortal = false
        withAnimation(.spring(response: 0.28, dampingFraction: 0.86)) {
            configProvider = provider
        }
    }

    func closeConfigSheet() {
        openedExternalPortal = false
        isVerifyingKey = false
        withAnimation(.easeOut(duration: 0.18)) {
            configProvider = nil
        }
    }

    func clearKeyFeedback() {
        keyInfoMessage = nil
        keyWarningMessage = nil
        keyErrorMessage = nil
        suggestedSwitchPreset = nil
        billingHintURL = nil
        allowSkipVerifySave = false
    }

    func selectPreset(_ presetId: String) {
        selectedPresetId = presetId
        keyErrorMessage = nil
        suggestedSwitchPreset = nil
        billingHintURL = nil
        allowSkipVerifySave = false
        if !apiKeyInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            inspectApiKeyInput(apiKeyInput)
        }
    }

    func inspectApiKeyInput(_ raw: String) {
        guard let provider = configProvider else { return }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            keyInfoMessage = nil
            keyWarningMessage = nil
            keyErrorMessage = nil
            return
        }
        let res = ClhubService.sanitizeApiKey(raw, for: provider.id, currentPresetId: selectedPresetId)
        if let autoId = res.autoSwitchPresetId, provider.presets.contains(where: { $0.id == autoId }) {
            selectedPresetId = autoId
        }
        keyInfoMessage = res.infoNote
        keyWarningMessage = res.warningNote
        if res.validationError == nil {
            keyErrorMessage = nil
        }
    }

    func openExternalPortal(urlString: String) {
        openedExternalPortal = true
        ClhubService.openURL(urlString)
    }

    func launchFocused() {
        if configProvider != nil {
            if configProvider?.auth == "api" {
                verifyAndSaveApiKey()
            }
            return
        }
        selectOrLaunch(index: focusedIndex)
    }

    func triggerLaunch(_ provider: ProviderGateway) {
        UserDefaults.standard.set(provider.id, forKey: lastProviderKey)
        withAnimation(.easeOut(duration: 0.14)) {
            launchingProviderId = provider.id
        }
        NSHapticFeedbackManager.defaultPerformer.perform(.generic, performanceTime: .now)

        let dir = workingDir
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.16) { [weak self] in
            self?.launchingProviderId = nil
            self?.onDismiss?()
            DispatchQueue.global(qos: .userInitiated).async {
                ClhubService.launchInTerminal(provider: provider, workingDir: dir)
            }
        }
    }

    /// Save switched region/plan without requiring re-entry of an already-saved API key.
    func savePresetOnlyAndLaunch() {
        guard let provider = configProvider, let preset = activeSelectedPreset else { return }
        do {
            try ClhubService.saveEndpointPreset(providerId: provider.id, preset: preset)
            let savedId = provider.id
            closeConfigSheet()
            reloadProviders()
            if let idx = providers.firstIndex(where: { $0.id == savedId }) {
                wheelPosition = Double(idx)
                triggerLaunch(providers[idx])
            }
        } catch {
            keyErrorMessage = "保存站点失败：\(error.localizedDescription)"
        }
    }

    /// Primary beginner-proof flow: sanitize -> live HTTP verify -> save 0600 key + endpoint JSON -> launch Terminal!
    func verifyAndSaveApiKey() {
        guard let provider = configProvider, !isVerifyingKey else { return }

        // If editing an already-ready provider and key box is blank, just persist the chosen region preset!
        let trimmedRaw = apiKeyInput.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmedRaw.isEmpty && provider.readiness.isReady {
            savePresetOnlyAndLaunch()
            return
        }

        let sanitized = ClhubService.sanitizeApiKey(apiKeyInput, for: provider.id, currentPresetId: selectedPresetId)
        if let autoId = sanitized.autoSwitchPresetId, provider.presets.contains(where: { $0.id == autoId }) {
            selectedPresetId = autoId
        }
        keyInfoMessage = sanitized.infoNote
        keyWarningMessage = sanitized.warningNote

        if let validationErr = sanitized.validationError {
            keyErrorMessage = validationErr
            return
        }

        // Write cleaned key back so user sees exact sanitized string if toggled visible
        apiKeyInput = sanitized.cleaned

        guard let preset = activeSelectedPreset else {
            persistAndLaunch(providerId: provider.id, cleanedKey: sanitized.cleaned, preset: nil)
            return
        }

        isVerifyingKey = true
        keyErrorMessage = nil
        suggestedSwitchPreset = nil
        billingHintURL = nil
        allowSkipVerifySave = false

        ClhubService.verifyApiKey(provider: provider, preset: preset, cleanedKey: sanitized.cleaned) { [weak self] outcome in
            DispatchQueue.main.async {
                guard let self = self, self.configProvider?.id == provider.id else { return }
                self.isVerifyingKey = false
                switch outcome {
                case .valid(let note):
                    self.keyInfoMessage = note
                    self.persistAndLaunch(providerId: provider.id, cleanedKey: sanitized.cleaned, preset: preset)
                case .rateLimited(let note):
                    self.keyInfoMessage = note
                    self.persistAndLaunch(providerId: provider.id, cleanedKey: sanitized.cleaned, preset: preset)
                case .authFailed(let msg, let suggested):
                    self.keyErrorMessage = msg
                    self.suggestedSwitchPreset = suggested
                    self.allowSkipVerifySave = true
                case .zeroBalance(let msg, let billing):
                    self.keyErrorMessage = msg
                    self.billingHintURL = billing
                    self.allowSkipVerifySave = true
                case .networkError(let msg, _):
                    self.keyErrorMessage = msg
                    self.allowSkipVerifySave = true
                }
            }
        }
    }

    func switchToSuggestedPresetAndRetry() {
        guard let alt = suggestedSwitchPreset else { return }
        selectedPresetId = alt.id
        suggestedSwitchPreset = nil
        keyErrorMessage = nil
        verifyAndSaveApiKey()
    }

    func forceSaveWithoutVerify() {
        guard let provider = configProvider else { return }
        let sanitized = ClhubService.sanitizeApiKey(apiKeyInput, for: provider.id, currentPresetId: selectedPresetId)
        if let err = sanitized.validationError {
            keyErrorMessage = err
            return
        }
        persistAndLaunch(providerId: provider.id, cleanedKey: sanitized.cleaned, preset: activeSelectedPreset)
    }

    /// Handle `clhub://activate?key=<token>&provider=wenqu_pool&preset=pool` (also accepts legacy `wenyuan_pool`).
    func handleActivationURL(_ url: URL) {
        guard url.scheme?.lowercased() == "clhub",
              url.host?.lowercased() == "activate",
              let comps = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return
        }
        let items = comps.queryItems ?? []
        let rawKey = items.first(where: { $0.name == "key" })?.value ?? ""
        let rawProvider = items.first(where: { $0.name == "provider" })?.value ?? "wenyuan_pool"
        let providerId = rawProvider == "wenqu_pool" ? "wenyuan_pool" : rawProvider
        let presetId = items.first(where: { $0.name == "preset" })?.value
            ?? ClhubService.catalog[providerId]?.defaultPresetId
            ?? "pool"

        let sanitized = ClhubService.sanitizeApiKey(rawKey, for: providerId, currentPresetId: presetId)
        if let err = sanitized.validationError {
            showActivationBanner("激活失败：\(err)")
            return
        }

        let resolvedPresetId = sanitized.autoSwitchPresetId ?? presetId
        let preset = ClhubService.catalog[providerId]?.presets.first(where: { $0.id == resolvedPresetId })
            ?? ClhubService.catalog[providerId]?.presets.first

        do {
            try ClhubService.saveApiKey(providerId: providerId, cleanedKey: sanitized.cleaned)
            if let preset = preset {
                try ClhubService.saveEndpointPreset(providerId: providerId, preset: preset)
            }
            closeConfigSheet()
            reloadProviders()
            if let idx = providers.firstIndex(where: { $0.id == providerId }) {
                withAnimation(.interpolatingSpring(stiffness: 260, damping: 24)) {
                    wheelPosition = Double(idx)
                }
                lastDetentIndex = idx
            }
            let displayName = ClhubService.catalog[providerId]?.displayName ?? providerId
            let presetLabel = preset.map { "（\($0.shortLabel)）" } ?? ""
            NSHapticFeedbackManager.defaultPerformer.perform(.levelChange, performanceTime: .now)
            showActivationBanner("已一键激活「\(displayName)」\(presetLabel)，点击即可启动")
        } catch {
            showActivationBanner("激活保存失败：\(error.localizedDescription)")
        }
    }

    private func showActivationBanner(_ message: String) {
        withAnimation(.easeOut(duration: 0.2)) {
            activationBannerMessage = message
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 4.5) { [weak self] in
            guard let self = self, self.activationBannerMessage == message else { return }
            withAnimation(.easeOut(duration: 0.25)) {
                self.activationBannerMessage = nil
            }
        }
    }

    private func persistAndLaunch(providerId: String, cleanedKey: String, preset: EndpointPreset?) {
        do {
            try ClhubService.saveApiKey(providerId: providerId, cleanedKey: cleanedKey)
            if let preset = preset {
                try ClhubService.saveEndpointPreset(providerId: providerId, preset: preset)
            }
            apiKeyInput = ""
            clearKeyFeedback()
            closeConfigSheet()
            reloadProviders()
            if let idx = providers.firstIndex(where: { $0.id == providerId }) {
                wheelPosition = Double(idx)
                triggerLaunch(providers[idx])
            }
        } catch {
            keyErrorMessage = error.localizedDescription
        }
    }

    // MARK: - Guided Setup Actions (Ollama / Claude / AGY / Codex)

    func performSetupAction(_ action: SetupActionKind) {
        switch action {
        case .installClaude:
            closeConfigSheet()
            onDismiss?()
            DispatchQueue.global(qos: .userInitiated).async {
                ClhubService.runCommandInTerminal("curl -fsSL https://claude.ai/install.sh | bash", tag: "install-claude")
            }
        case .installAgy:
            openExternalPortal(urlString: "https://antigravity.google/")
        case .installCodexBridge:
            openExternalPortal(urlString: "https://chatgpt.com/codex")
        case .ollamaNotInstalled:
            openExternalPortal(urlString: "https://ollama.com/download")
        case .ollamaStopped:
            setupStatusMessage = "正在启动 Ollama，约 2 秒后自动检测…"
            if !ClhubService.launchOllamaApp() {
                ClhubService.runCommandInTerminal("ollama serve", tag: "ollama-serve")
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.2) { [weak self] in
                self?.refreshProvidersAsync {
                    guard let self = self else { return }
                    if let p = self.configProvider, p.readiness.isReady {
                        self.setupStatusMessage = "Ollama 已就绪！"
                    } else {
                        self.setupStatusMessage = "尚未连上 11434 端口，请稍等几秒再点「重新检测」"
                    }
                }
            }
        case .ollamaNoModels:
            closeConfigSheet()
            onDismiss?()
            DispatchQueue.global(qos: .userInitiated).async {
                ClhubService.runCommandInTerminal("ollama pull qwen2.5-coder:7b", tag: "ollama-pull")
            }
        }
    }

    func recheckCurrentSetup() {
        setupStatusMessage = "正在重新检测…"
        refreshProvidersAsync { [weak self] in
            guard let self = self else { return }
            if let p = self.configProvider, p.readiness.isReady {
                self.setupStatusMessage = "检测通过，已可以直接启动！"
            } else if let p = self.configProvider, case .needsSetup(let reason, _) = p.readiness {
                self.setupStatusMessage = "当前状态：\(reason)"
            } else {
                self.setupStatusMessage = nil
            }
        }
    }

    func chooseWorkingDirectory(suppressAutoDismiss: (Bool) -> Void) {
        suppressAutoDismiss(true)
        let panel = NSOpenPanel()
        panel.title = "选择终端打开的工作文件夹"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.directoryURL = URL(fileURLWithPath: workingDir)
        let response = panel.runModal()
        suppressAutoDismiss(false)
        if response == .OK, let url = panel.url {
            workingDir = url.path
            UserDefaults.standard.set(url.path, forKey: workingDirKey)
        }
    }

    var shortWorkingDirLabel: String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        if workingDir == home { return "~" }
        if workingDir.hasPrefix(home + "/") {
            let rel = String(workingDir.dropFirst(home.count + 1))
            let parts = rel.split(separator: "/")
            if parts.count > 2 {
                return "~/…/\(parts.last!)"
            }
            return "~/\(rel)"
        }
        return URL(fileURLWithPath: workingDir).lastPathComponent
    }
}

// MARK: - Living clhub Icon (Left Axis: 3 converging tracks -> vermilion pivot -> rotating ivory arrow)

struct LivingClhubHubView: View {
    let arrowAngleDegrees: Double
    let isLaunching: Bool
    let isBreathing: Bool

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 34, style: .continuous)
                .fill(
                    RadialGradient(
                        colors: [
                            Color(red: 0.25, green: 0.17, blue: 0.14),
                            Color(red: 0.10, green: 0.09, blue: 0.085),
                            Color(red: 0.065, green: 0.06, blue: 0.058),
                        ],
                        center: .center,
                        startRadius: 8,
                        endRadius: 82
                    )
                )
                .frame(width: 146, height: 146)
                .overlay(
                    RoundedRectangle(cornerRadius: 34, style: .continuous)
                        .stroke(
                            LinearGradient(
                                colors: [Color.white.opacity(0.22), Color.white.opacity(0.05)],
                                startPoint: .topLeading,
                                endPoint: .bottomTrailing
                            ),
                            lineWidth: 1.5
                        )
                )
                .shadow(color: .black.opacity(0.62), radius: 22, x: 0, y: 12)
                .scaleEffect(isLaunching ? 0.94 : 1.0)

            Canvas { ctx, size in
                let cx = size.width / 2.0
                let cy = size.height / 2.0

                let trackOffsets: [(CGFloat, Double)] = [(-30, 0.34), (0, 0.54), (30, 0.34)]
                for (dy, alpha) in trackOffsets {
                    var path = Path()
                    path.move(to: CGPoint(x: cx - 46, y: cy + dy))
                    if dy == 0 {
                        path.addLine(to: CGPoint(x: cx, y: cy))
                    } else {
                        path.addCurve(
                            to: CGPoint(x: cx, y: cy),
                            control1: CGPoint(x: cx - 22, y: cy + dy),
                            control2: CGPoint(x: cx - 18, y: cy + dy * 0.22)
                        )
                    }
                    ctx.stroke(
                        path,
                        with: .color(Color(red: 0.96, green: 0.94, blue: 0.91).opacity(alpha)),
                        style: StrokeStyle(lineWidth: 7.5, lineCap: .round)
                    )
                    let dotAlpha = dy == 0 ? 0.88 : 0.45
                    let dotRect = CGRect(x: cx - 46 - 6.5, y: cy + dy - 6.5, width: 13, height: 13)
                    ctx.fill(Path(ellipseIn: dotRect), with: .color(Color(red: 0.96, green: 0.94, blue: 0.91).opacity(dotAlpha)))
                }
            }
            .frame(width: 146, height: 146)
            .opacity(isBreathing ? 0.92 : 0.72)

            Canvas { ctx, size in
                let cx = size.width / 2.0
                let cy = size.height / 2.0

                var shaft = Path()
                shaft.move(to: CGPoint(x: cx, y: cy))
                shaft.addLine(to: CGPoint(x: cx + 44, y: cy))
                ctx.stroke(
                    shaft,
                    with: .color(Color(red: 0.98, green: 0.97, blue: 0.95)),
                    style: StrokeStyle(lineWidth: 10.0, lineCap: .round)
                )

                var head = Path()
                head.move(to: CGPoint(x: cx + 27, y: cy - 17))
                head.addLine(to: CGPoint(x: cx + 46, y: cy))
                head.addLine(to: CGPoint(x: cx + 27, y: cy + 17))
                ctx.stroke(
                    head,
                    with: .color(Color(red: 0.98, green: 0.97, blue: 0.95)),
                    style: StrokeStyle(lineWidth: 10.0, lineCap: .round, lineJoin: .round)
                )
            }
            .frame(width: 146, height: 146)
            .rotationEffect(.degrees(arrowAngleDegrees))
            .animation(.interpolatingSpring(stiffness: 270, damping: 22), value: arrowAngleDegrees)

            Circle()
                .fill(Color(red: 0.875, green: 0.392, blue: 0.294))
                .frame(width: 32, height: 32)
                .shadow(color: Color(red: 0.875, green: 0.392, blue: 0.294).opacity(isLaunching ? 0.8 : 0.35), radius: isLaunching ? 14 : 6)
            Circle()
                .fill(Color(red: 0.08, green: 0.075, blue: 0.07))
                .frame(width: 12, height: 12)
        }
    }
}

// MARK: - Main Frameless Left-Hub / Right-Arc Watch Aperture View (Scheme 2)

private extension View {
    func clhubMinTapTarget(square: Bool = false) -> some View {
        self.frame(minWidth: square ? 28 : nil, minHeight: 28)
    }
}

struct ClhubLivingDialView: View {
    @ObservedObject var vm: DialViewModel
    let onSuppressAutoDismiss: (Bool) -> Void

    private let canvasWidth: CGFloat = 650
    private let canvasHeight: CGFloat = 500
    private let hubCenter = CGPoint(x: 132, y: 230)
    private let arcRadius: CGFloat = 204
    private let stepAngleDeg: Double = 28.0

    var body: some View {
        ZStack {
            // Soft atmospheric dark glass aura — NO hard square window chrome!
            RoundedRectangle(cornerRadius: 38, style: .continuous)
                .fill(
                    RadialGradient(
                        colors: [
                            Color(red: 0.13, green: 0.12, blue: 0.11).opacity(0.92),
                            Color(red: 0.07, green: 0.066, blue: 0.062).opacity(0.94),
                        ],
                        center: UnitPoint(x: 0.32, y: 0.46),
                        startRadius: 20,
                        endRadius: 360
                    )
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 38, style: .continuous)
                        .stroke(Color.white.opacity(0.11), lineWidth: 1)
                )
                .shadow(color: .black.opacity(0.55), radius: 34, x: 0, y: 18)

            // Curved watch-window dotted track + live vermilion guide ray
            Canvas { ctx, _ in
                var arc = Path()
                arc.addArc(
                    center: hubCenter,
                    radius: arcRadius,
                    startAngle: .degrees(-66),
                    endAngle: .degrees(66),
                    clockwise: false
                )
                ctx.stroke(
                    arc,
                    with: .linearGradient(
                        Gradient(colors: [
                            Color(red: 0.96, green: 0.94, blue: 0.91).opacity(0.0),
                            Color(red: 0.96, green: 0.94, blue: 0.91).opacity(0.22),
                            Color(red: 0.875, green: 0.392, blue: 0.294).opacity(0.52),
                            Color(red: 0.96, green: 0.94, blue: 0.91).opacity(0.22),
                            Color(red: 0.96, green: 0.94, blue: 0.91).opacity(0.0),
                        ]),
                        startPoint: CGPoint(x: 320, y: 40),
                        endPoint: CGPoint(x: 320, y: 420)
                    ),
                    style: StrokeStyle(lineWidth: 2, dash: [4, 6])
                )

                let rad = vm.arrowAngleDegrees * .pi / 180.0
                let start = CGPoint(x: hubCenter.x + cos(rad) * 74, y: hubCenter.y + sin(rad) * 74)
                let end = CGPoint(x: hubCenter.x + cos(rad) * (arcRadius - 42), y: hubCenter.y + sin(rad) * (arcRadius - 42))
                var ray = Path()
                ray.move(to: start)
                ray.addLine(to: end)
                ctx.stroke(
                    ray,
                    with: .color(Color(red: 0.875, green: 0.392, blue: 0.294).opacity(0.45)),
                    style: StrokeStyle(lineWidth: 2, lineCap: .round, dash: [4, 5])
                )
            }
            .allowsHitTesting(false)

            // One-click activation confirmation pill (clhub://activate)
            if let banner = vm.activationBannerMessage {
                HStack(spacing: 6) {
                    Image(systemName: banner.contains("失败") ? "exclamationmark.triangle.fill" : "checkmark.seal.fill")
                        .font(.system(size: 11))
                        .foregroundColor(banner.contains("失败") ? Color(red: 0.95, green: 0.72, blue: 0.30) : Color(red: 0.35, green: 0.84, blue: 0.60))
                    Text(banner)
                        .font(.system(size: 11, weight: .medium))
                        .foregroundColor(Color(red: 0.98, green: 0.97, blue: 0.95))
                        .lineLimit(1)
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 5)
                .background(Color(red: 0.12, green: 0.18, blue: 0.14).opacity(0.95))
                .overlay(Capsule().stroke(Color(red: 0.35, green: 0.84, blue: 0.60).opacity(0.45), lineWidth: 1))
                .clipShape(Capsule())
                .position(x: canvasWidth / 2.0, y: 24)
                .zIndex(40)
                .transition(.opacity)
            } else if let missingMsg = vm.prerequisites.missingSummary {
                Button {
                    if !vm.prerequisites.claudeInstalled {
                        vm.performSetupAction(.installClaude)
                    } else {
                        vm.openExternalPortal(urlString: "https://www.huanghao.ink/tools/clhub/")
                    }
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "exclamationmark.triangle.fill")
                            .font(.system(size: 11))
                            .foregroundColor(Color(red: 0.95, green: 0.72, blue: 0.30))
                        Text(missingMsg)
                            .font(.system(size: 11, weight: .medium))
                            .foregroundColor(Color(red: 0.98, green: 0.95, blue: 0.90))
                    }
                    .padding(.horizontal, 12)
                    .padding(.vertical, 5)
                    .background(Color(red: 0.25, green: 0.16, blue: 0.08).opacity(0.92))
                    .overlay(Capsule().stroke(Color(red: 0.95, green: 0.72, blue: 0.30).opacity(0.45), lineWidth: 1))
                    .clipShape(Capsule())
                }
                .buttonStyle(.plain)
                .position(x: canvasWidth / 2.0, y: 24)
                .zIndex(35)
            } else {
                // Top step chevron
                Button {
                    vm.step(by: -1)
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: "chevron.up")
                            .font(.system(size: 10, weight: .semibold))
                        Text("滚轮 / 上滑切换")
                            .font(.system(size: 11, weight: .medium))
                    }
                    .foregroundColor(Color(red: 0.96, green: 0.94, blue: 0.91).opacity(0.72))
                    .padding(.horizontal, 10)
                    .padding(.vertical, 4)
                    .clhubMinTapTarget()
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .position(x: 344, y: 34)
            }

            // Bottom step chevron + real ready count
            Button {
                vm.step(by: 1)
            } label: {
                let readyCount = vm.providers.filter { $0.readiness.isReady }.count
                HStack(spacing: 4) {
                    Image(systemName: "chevron.down")
                        .font(.system(size: 10, weight: .semibold))
                    Text("\(readyCount)/\(vm.providers.count) 家已就绪 · ESC 收起")
                        .font(.system(size: 11, weight: .medium))
                }
                .foregroundColor(Color(red: 0.96, green: 0.94, blue: 0.91).opacity(0.72))
                .padding(.horizontal, 10)
                .padding(.vertical, 4)
                .clhubMinTapTarget()
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .position(x: 344, y: 454)

            // Right Arc Window: ONLY 3 models crisp in focus, ±2 ghostly blurred ("若隐若现"), others hidden
            ForEach(Array(vm.providers.enumerated()), id: \.element.id) { idx, provider in
                let delta = vm.circularDelta(for: idx)
                let absDelta = abs(delta)

                if absDelta <= 2.35 {
                    let angleRad = (delta * stepAngleDeg) * .pi / 180.0
                    let nx = hubCenter.x + cos(angleRad) * arcRadius
                    let ny = hubCenter.y + sin(angleRad) * arcRadius

                    let isCenter = absDelta < 0.45
                    let isClearNeighbor = absDelta >= 0.45 && absDelta <= 1.35
                    let isHovered = (vm.hoveredIndex == idx)

                    let scale: CGFloat = isCenter ? 1.0 : (isClearNeighbor ? 0.74 : 0.55)
                    let opacity: Double = {
                        if isCenter { return 1.0 }
                        if isClearNeighbor { return isHovered ? 0.94 : 0.72 }
                        let t = max(0, min(1, (2.35 - absDelta) / 1.0))
                        return 0.08 + t * 0.18
                    }()
                    let blurRadius: CGFloat = (isCenter || isClearNeighbor) ? 0.0 : CGFloat((absDelta - 1.35) * 3.8)
                    let showLabel = isCenter || isClearNeighbor
                    let isHighlighted = isHovered || (vm.hoveredIndex == nil && isCenter)

                    ProviderArcRowView(
                        provider: provider,
                        isCenter: isCenter,
                        isHighlighted: isHighlighted,
                        isLaunching: vm.launchingProviderId == provider.id,
                        showLabel: showLabel,
                        scale: scale,
                        onOpenConfig: {
                            vm.openConfigSheet(for: provider)
                        }
                    )
                    .opacity(opacity)
                    .blur(radius: blurRadius)
                    .position(x: nx + (showLabel ? 119 : 0), y: ny)
                    .zIndex(isCenter ? 20 : (isClearNeighbor ? 10 : 1))
                    .allowsHitTesting((isCenter || isClearNeighbor) && vm.configProvider == nil)
                    .onHover { inside in
                        if inside {
                            vm.hoveredIndex = idx
                        } else if vm.hoveredIndex == idx {
                            vm.hoveredIndex = nil
                        }
                    }
                    .onTapGesture {
                        vm.selectOrLaunch(index: idx)
                    }
                }
            }

            // Left Axis: The Living clhub Icon dead-centered at hubCenter
            Button {
                vm.launchFocused()
            } label: {
                LivingClhubHubView(
                    arrowAngleDegrees: vm.arrowAngleDegrees,
                    isLaunching: vm.launchingProviderId != nil,
                    isBreathing: vm.isBreathing
                )
            }
            .buttonStyle(.plain)
            .help("点击直接启动当前指针所指的模型")
            .accessibilityLabel("启动当前选中的模型")
            .position(x: hubCenter.x, y: hubCenter.y)
            .zIndex(30)
            .allowsHitTesting(vm.configProvider == nil)

            // Subtle work folder selector pill tucked neatly below the living hub
            Button {
                vm.chooseWorkingDirectory(suppressAutoDismiss: onSuppressAutoDismiss)
            } label: {
                HStack(spacing: 5) {
                    Image(systemName: "folder.fill")
                        .font(.system(size: 10))
                        .foregroundColor(Color(red: 0.875, green: 0.392, blue: 0.294).opacity(0.88))
                    Text(vm.shortWorkingDirLabel)
                        .font(.system(size: 11, weight: .medium))
                        .foregroundColor(Color(red: 0.96, green: 0.94, blue: 0.91).opacity(0.76))
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
                .padding(.horizontal, 11)
                .padding(.vertical, 5)
                .background(Color.white.opacity(0.06))
                .overlay(Capsule().stroke(Color.white.opacity(0.11), lineWidth: 1))
                .clipShape(Capsule())
                .clhubMinTapTarget()
                .contentShape(Capsule())
            }
            .buttonStyle(.plain)
            .help("点击切换终端启动的工作文件夹")
            .position(x: hubCenter.x, y: hubCenter.y + 98)
            .zIndex(30)
            .allowsHitTesting(vm.configProvider == nil)

            // Beginner-proof Config / Guided Setup Overlay Card
            if let activeProvider = vm.configProvider {
                RoundedRectangle(cornerRadius: 38, style: .continuous)
                    .fill(Color.black.opacity(0.52))
                    .onTapGesture {
                        vm.closeConfigSheet()
                    }
                    .zIndex(45)
                    .transition(.opacity)

                ProviderConfigCardView(vm: vm, provider: activeProvider)
                    .zIndex(50)
                    .transition(.scale(scale: 0.96).combined(with: .opacity))
            }
        }
        .frame(width: canvasWidth, height: canvasHeight)
        .preferredColorScheme(.dark)
        .onContinuousHover(coordinateSpace: .local) { phase in
            guard vm.configProvider == nil else { return }
            switch phase {
            case .active(let pt):
                let dx = pt.x - hubCenter.x
                let dy = pt.y - hubCenter.y
                if dx > 24 {
                    let deg = max(-48.0, min(48.0, atan2(dy, dx) * 180.0 / .pi))
                    if abs((vm.livePointerAngle ?? 999.0) - deg) > 0.6 {
                        vm.livePointerAngle = deg
                    }
                } else if vm.livePointerAngle != nil {
                    vm.livePointerAngle = nil
                }
            case .ended:
                if vm.livePointerAngle != nil {
                    vm.livePointerAngle = nil
                }
            }
        }
        .onAppear {
            withAnimation(.spring(response: 0.42, dampingFraction: 0.78)) {
                vm.isBreathing = true
            }
        }
    }
}

// MARK: - Provider Arc Row

struct ProviderArcRowView: View {
    let provider: ProviderGateway
    let isCenter: Bool
    let isHighlighted: Bool
    let isLaunching: Bool
    let showLabel: Bool
    let scale: CGFloat
    let onOpenConfig: () -> Void

    private var statusDotColor: Color {
        switch provider.readiness {
        case .ready:
            return Color(red: 0.25, green: 0.73, blue: 0.49) // Green: verified ready
        case .needsKey:
            return Color(red: 0.90, green: 0.66, blue: 0.23) // Amber: needs API Key
        case .needsSetup:
            return Color(red: 0.36, green: 0.64, blue: 0.97) // Blue: needs CLI / Ollama start
        }
    }

    private var networkBadgeColor: Color {
        switch provider.networkTag {
        case .cnDirect:
            return Color(red: 0.25, green: 0.73, blue: 0.56)
        case .needsProxy:
            return Color(red: 0.66, green: 0.68, blue: 0.96)
        case .offline:
            return Color(red: 0.72, green: 0.80, blue: 0.70)
        }
    }

    var body: some View {
        let isReady = provider.readiness.isReady
        HStack(spacing: 14) {
            ZStack {
                if isHighlighted {
                    Circle()
                        .fill(Color(red: 0.875, green: 0.392, blue: 0.294).opacity(isLaunching ? 0.36 : 0.18))
                        .frame(width: 78 * scale, height: 78 * scale)
                        .overlay(
                            Circle().stroke(
                                Color(red: 0.875, green: 0.392, blue: 0.294),
                                lineWidth: isCenter ? 2.4 : 1.6
                            )
                        )
                }

                Circle()
                    .fill(isHighlighted ? Color(red: 0.16, green: 0.15, blue: 0.14) : Color(red: 0.11, green: 0.105, blue: 0.10))
                    .frame(width: 64 * scale, height: 64 * scale)
                    .overlay(
                        Circle().stroke(
                            isHighlighted ? Color(red: 0.875, green: 0.392, blue: 0.294) : Color.white.opacity(isReady ? 0.18 : 0.08),
                            lineWidth: 1.4
                        )
                    )

                if provider.needsLightBackdrop {
                    Circle()
                        .fill(Color(red: 0.96, green: 0.94, blue: 0.91))
                        .frame(width: 52 * scale, height: 52 * scale)
                        .opacity(isReady ? 1.0 : 0.48)
                }

                if let nsImg = ClhubService.loadLogoImage(for: provider.id) {
                    Image(nsImage: nsImg)
                        .resizable()
                        .aspectRatio(contentMode: .fit)
                        .frame(width: 38 * scale, height: 38 * scale)
                        .clipShape(Circle())
                        .opacity(isReady ? 1.0 : 0.48)
                } else {
                    Text(String(provider.displayName.prefix(2)))
                        .font(.system(size: 16 * scale, weight: .bold))
                        .foregroundColor(.white)
                }

                if showLabel {
                    Circle()
                        .fill(statusDotColor)
                        .frame(width: 10 * scale, height: 10 * scale)
                        .overlay(Circle().stroke(Color(red: 0.08, green: 0.075, blue: 0.07), lineWidth: 2))
                        .offset(x: 22 * scale, y: -22 * scale)
                }
            }
            .frame(width: 78, height: 78)

            if showLabel {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        Text(provider.displayName)
                            .font(.system(size: isCenter ? 16.5 : 13.5, weight: isCenter ? .semibold : .medium))
                            .foregroundColor(Color(red: 0.98, green: 0.97, blue: 0.95).opacity(isCenter ? 1.0 : 0.80))
                            .lineLimit(1)

                        if isCenter {
                            Text(provider.networkTag.label)
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundColor(networkBadgeColor)
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1.5)
                                .background(networkBadgeColor.opacity(0.14))
                                .clipShape(Capsule())

                            if provider.supportsConfigSheet && isReady {
                                Button(action: onOpenConfig) {
                                    Image(systemName: "gearshape.fill")
                                        .font(.system(size: 11))
                                        .foregroundColor(Color.white.opacity(0.60))
                                        .clhubMinTapTarget(square: true)
                                        .contentShape(Circle())
                                }
                                .buttonStyle(.plain)
                                .help("切换站点 / 更换 API Key")
                                .accessibilityLabel("切换站点或更换 API Key")
                            }
                        }
                    }

                    if isCenter {
                        HStack(spacing: 5) {
                            Text(provider.tagline)
                                .font(.system(size: 11.5))
                                .foregroundColor(Color(red: 0.96, green: 0.94, blue: 0.91).opacity(0.72))
                            Text("·")
                                .foregroundColor(.white.opacity(0.56))
                            switch provider.readiness {
                            case .ready:
                                Text("点击直开 \(provider.commandName) ↗")
                                    .font(.system(size: 11.5, weight: .semibold))
                                    .foregroundColor(Color(red: 0.95, green: 0.56, blue: 0.48))
                            case .needsKey:
                                Text("点击配置 Key 启用")
                                    .font(.system(size: 11.5, weight: .semibold))
                                    .foregroundColor(Color(red: 0.94, green: 0.72, blue: 0.30))
                            case .needsSetup(let reason, _):
                                Text(reason)
                                    .font(.system(size: 11.5, weight: .semibold))
                                    .foregroundColor(Color(red: 0.52, green: 0.76, blue: 0.99))
                            }
                        }
                        .lineLimit(1)
                    }
                }
                .frame(width: 224, alignment: .leading)
            }
        }
        .contentShape(Rectangle())
    }
}

// MARK: - Beginner-Proof Config & Guided Setup Card

struct ProviderConfigCardView: View {
    @ObservedObject var vm: DialViewModel
    let provider: ProviderGateway

    /// Deepened brand vermilion (#C4462F) for solid white-text buttons: WCAG 4.92:1 & APCA -78.6.
    private let primaryActionVermilion = Color(red: 0.769, green: 0.275, blue: 0.184)

    private var selectedPreset: EndpointPreset? {
        vm.activeSelectedPreset
    }

    private var currentNetworkTag: NetworkTag {
        selectedPreset?.networkTag ?? provider.networkTag
    }

    private var networkColor: Color {
        switch currentNetworkTag {
        case .cnDirect: return Color(red: 0.25, green: 0.76, blue: 0.56)
        case .needsProxy: return Color(red: 0.66, green: 0.70, blue: 0.98)
        case .offline: return Color(red: 0.72, green: 0.82, blue: 0.70)
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 11) {
            // Header
            HStack(spacing: 10) {
                ZStack {
                    Circle()
                        .fill(provider.needsLightBackdrop ? Color(red: 0.96, green: 0.94, blue: 0.91) : Color.white.opacity(0.08))
                        .frame(width: 30, height: 30)
                    if let img = ClhubService.loadLogoImage(for: provider.id) {
                        Image(nsImage: img)
                            .resizable()
                            .aspectRatio(contentMode: .fit)
                            .frame(width: 22, height: 22)
                            .clipShape(Circle())
                    }
                }

                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 6) {
                        Text(provider.readiness.isReady ? "设置 \(provider.displayName)" : "启用 \(provider.displayName)")
                            .font(.system(size: 14.5, weight: .semibold))
                            .foregroundColor(Color(red: 0.98, green: 0.97, blue: 0.95))

                        Text(provider.accessModeLabel)
                            .font(.system(size: 10, weight: .medium))
                            .foregroundColor(Color(red: 0.95, green: 0.78, blue: 0.56))
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(Color(red: 0.875, green: 0.392, blue: 0.294).opacity(0.20))
                            .clipShape(Capsule())

                        Text(currentNetworkTag.label)
                            .font(.system(size: 10, weight: .medium))
                            .foregroundColor(networkColor)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(networkColor.opacity(0.16))
                            .clipShape(Capsule())
                    }
                }

                Spacer()

                Button {
                    vm.closeConfigSheet()
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 11))
                        .foregroundColor(.white.opacity(0.62))
                        .frame(width: 24, height: 24)
                        .background(Color.white.opacity(0.07))
                        .clipShape(Circle())
                        .clhubMinTapTarget(square: true)
                        .contentShape(Circle())
                }
                .buttonStyle(.plain)
                .help("关闭")
                .accessibilityLabel("关闭")
            }

            // Anti-mistake 1-sentence guidance (prevents web-subscription confusion!)
            HStack(alignment: .top, spacing: 7) {
                Image(systemName: "info.circle.fill")
                    .font(.system(size: 11.5))
                    .foregroundColor(Color(red: 0.92, green: 0.72, blue: 0.38))
                    .padding(.top, 1)
                Text(provider.antiMistakeHint)
                    .font(.system(size: 11.5))
                    .foregroundColor(Color(red: 0.96, green: 0.94, blue: 0.91).opacity(0.84))
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 7)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.white.opacity(0.05))
            .overlay(RoundedRectangle(cornerRadius: 9).stroke(Color.white.opacity(0.08), lineWidth: 1))
            .cornerRadius(9)

            if provider.auth == "api" {
                apiConfigBody
            } else {
                guidedSetupBody
            }
        }
        .padding(16)
        .frame(width: 564)
        .background(Color(red: 0.11, green: 0.105, blue: 0.10).opacity(0.98))
        .overlay(
            RoundedRectangle(cornerRadius: 20, style: .continuous)
                .stroke(Color(red: 0.875, green: 0.392, blue: 0.294).opacity(0.55), lineWidth: 1.2)
        )
        .cornerRadius(20)
        .shadow(color: .black.opacity(0.68), radius: 26, x: 0, y: 14)
    }

    @ViewBuilder
    private var apiConfigBody: some View {
        // Region / Subscription Plan preset switcher (for Zhipu, Kimi, MiniMax, Qwen, MiMo)
        if provider.presets.count > 1 {
            VStack(alignment: .leading, spacing: 5) {
                Text("选择站点 / 套餐节点")
                    .font(.system(size: 11, weight: .medium))
                    .foregroundColor(.white.opacity(0.70))

                HStack(spacing: 6) {
                    ForEach(provider.presets) { preset in
                        let selected = (preset.id == (selectedPreset?.id ?? ""))
                        Button {
                            vm.selectPreset(preset.id)
                        } label: {
                            Text(preset.shortLabel)
                                .font(.system(size: 11.5, weight: selected ? .semibold : .medium))
                                .foregroundColor(selected ? .white : .white.opacity(0.72))
                                .padding(.horizontal, 10)
                                .padding(.vertical, 5.5)
                                .background(selected ? primaryActionVermilion : Color.white.opacity(0.07))
                                .overlay(
                                    RoundedRectangle(cornerRadius: 8)
                                        .stroke(selected ? Color.clear : Color.white.opacity(0.12), lineWidth: 1)
                                )
                                .cornerRadius(8)
                                .clhubMinTapTarget()
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                    Spacer()
                }
            }
        }

        // API Key Input + Official Portal link
        HStack(spacing: 8) {
            HStack(spacing: 6) {
                let placeholder: String = {
                    if provider.readiness.isReady {
                        return "已配置密钥（留空仅切站点，或粘贴新 Key 替换）"
                    }
                    let hint = selectedPreset?.keyPrefixHint ?? ""
                    return hint.isEmpty ? "粘贴 API Key（自动去空格与引号）" : "粘贴 \(hint)（自动去空格与引号）"
                }()

                Group {
                    if vm.showRawKey {
                        TextField(placeholder, text: $vm.apiKeyInput)
                    } else {
                        SecureField(placeholder, text: $vm.apiKeyInput)
                    }
                }
                .textFieldStyle(.plain)
                .font(.system(size: 12.5))
                .foregroundColor(.white)
                .onChange(of: vm.apiKeyInput) { newVal in
                    vm.inspectApiKeyInput(newVal)
                }
                .onSubmit {
                    vm.verifyAndSaveApiKey()
                }

                Button {
                    if let clip = NSPasteboard.general.string(forType: .string) {
                        vm.apiKeyInput = clip
                        vm.inspectApiKeyInput(clip)
                    }
                } label: {
                    Text("粘贴")
                        .font(.system(size: 10.5, weight: .medium))
                        .foregroundColor(Color(red: 0.96, green: 0.86, blue: 0.78).opacity(0.88))
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2.5)
                        .background(Color.white.opacity(0.08))
                        .cornerRadius(5)
                        .clhubMinTapTarget()
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .help("一键从剪贴板粘贴 API Key")
                .accessibilityLabel("从剪贴板粘贴 API Key")

                Button {
                    vm.showRawKey.toggle()
                } label: {
                    Image(systemName: vm.showRawKey ? "eye.slash" : "eye")
                        .font(.system(size: 11))
                        .foregroundColor(.white.opacity(0.60))
                        .clhubMinTapTarget(square: true)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .help(vm.showRawKey ? "隐藏密钥" : "明文核对粘贴内容")
                .accessibilityLabel(vm.showRawKey ? "隐藏密钥" : "显示密钥")
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 3)
            .background(Color.white.opacity(0.08))
            .overlay(RoundedRectangle(cornerRadius: 9).stroke(Color.white.opacity(0.18), lineWidth: 1))
            .cornerRadius(9)

            if let portal = selectedPreset?.portalURL, !portal.isEmpty {
                Button {
                    vm.openExternalPortal(urlString: portal)
                } label: {
                    HStack(spacing: 3) {
                        Text(provider.id == "wenyuan_pool" ? "获取专属钥匙" : "去官网拿 Key")
                            .font(.system(size: 11.5, weight: .medium))
                        Image(systemName: "arrow.up.right")
                            .font(.system(size: 10, weight: .medium))
                    }
                    .foregroundColor(Color(red: 0.96, green: 0.86, blue: 0.78))
                    .padding(.horizontal, 10)
                    .padding(.vertical, 7.5)
                    .background(Color.white.opacity(0.08))
                    .overlay(RoundedRectangle(cornerRadius: 9).stroke(Color.white.opacity(0.16), lineWidth: 1))
                    .cornerRadius(9)
                }
                .buttonStyle(.plain)
                .help("在浏览器打开当前站点密钥页，复制后点回本应用即可直接粘贴")
            }
        }

        if provider.id == "wenyuan_pool" {
            HStack(spacing: 12) {
                Button {
                    vm.openExternalPortal(urlString: "https://pool.huanghao.ink/pricing?utm_source=clhub&trigger=clhub_top_up")
                } label: {
                    Text("充值余额 ↗")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundColor(Color(red: 0.96, green: 0.86, blue: 0.78))
                }
                .buttonStyle(.plain)
                Button {
                    vm.openExternalPortal(urlString: "https://pool.huanghao.ink/redeem?utm_source=clhub&trigger=clhub_redeem")
                } label: {
                    Text("兑换码 ↗")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundColor(Color.white.opacity(0.75))
                }
                .buttonStyle(.plain)
                Button {
                    vm.openExternalPortal(urlString: "https://pool.huanghao.ink/docs?utm_source=clhub")
                } label: {
                    Text("接入说明 ↗")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundColor(Color.white.opacity(0.75))
                }
                .buttonStyle(.plain)
                Spacer()
            }
            .padding(.top, 2)
        }

        // .zshrc env shadowing notice
        if provider.envKeySet && !provider.keyEnv.isEmpty {
            Text("检测到终端环境变量 $\(provider.keyEnv)；保存后从本应用启动将自动优先使用这里的新密钥。")
                .font(.system(size: 10.5))
                .foregroundColor(Color(red: 0.80, green: 0.82, blue: 0.92).opacity(0.85))
        }

        // Inline auto-switch info / gentle prefix warning / verification errors
        if let info = vm.keyInfoMessage {
            HStack(spacing: 5) {
                Image(systemName: "checkmark.circle.fill")
                    .font(.system(size: 11))
                Text(info)
                    .font(.system(size: 11))
            }
            .foregroundColor(Color(red: 0.35, green: 0.84, blue: 0.60))
        }

        if let warn = vm.keyWarningMessage {
            HStack(spacing: 5) {
                Image(systemName: "exclamationmark.circle.fill")
                    .font(.system(size: 11))
                Text(warn)
                    .font(.system(size: 11))
            }
            .foregroundColor(Color(red: 0.95, green: 0.76, blue: 0.36))
        }

        if let err = vm.keyErrorMessage {
            VStack(alignment: .leading, spacing: 6) {
                Text(err)
                    .font(.system(size: 11.5))
                    .foregroundColor(Color(red: 0.98, green: 0.56, blue: 0.49))
                    .fixedSize(horizontal: false, vertical: true)

                HStack(spacing: 8) {
                    if let alt = vm.suggestedSwitchPreset {
                        Button {
                            vm.switchToSuggestedPresetAndRetry()
                        } label: {
                            Text("切到「\(alt.shortLabel)」重试")
                                .font(.system(size: 11, weight: .semibold))
                                .foregroundColor(.white)
                                .padding(.horizontal, 10)
                                .padding(.vertical, 5)
                                .background(primaryActionVermilion)
                                .cornerRadius(7)
                                .clhubMinTapTarget()
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }

                    if let billing = vm.billingHintURL {
                        Button {
                            vm.openExternalPortal(urlString: billing)
                        } label: {
                            Text("去官网充值 ↗")
                                .font(.system(size: 11, weight: .semibold))
                                .foregroundColor(Color(red: 0.98, green: 0.84, blue: 0.56))
                                .padding(.horizontal, 10)
                                .padding(.vertical, 5)
                                .background(Color.white.opacity(0.10))
                                .cornerRadius(7)
                                .clhubMinTapTarget()
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 7)
            .background(Color(red: 0.32, green: 0.12, blue: 0.10).opacity(0.45))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color(red: 0.96, green: 0.48, blue: 0.40).opacity(0.35), lineWidth: 1))
            .cornerRadius(8)
        }

        // Bottom Actions
        HStack(spacing: 10) {
            if vm.isVerifyingKey {
                ProgressView()
                    .controlSize(.small)
                    .scaleEffect(0.78)
                Text("正在连接 \(selectedPreset?.shortLabel ?? provider.displayName) 验证密钥…")
                    .font(.system(size: 11.5))
                    .foregroundColor(.white.opacity(0.68))
            } else {
                Text("密钥仅存本机 0600 文件，不上传第三方")
                    .font(.system(size: 10.5))
                    .foregroundColor(.white.opacity(0.70))
            }

            Spacer()

            if vm.allowSkipVerifySave && !vm.isVerifyingKey && !vm.apiKeyInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                Button("跳过验证保存") {
                    vm.forceSaveWithoutVerify()
                }
                .buttonStyle(.plain)
                .font(.system(size: 11.5, weight: .medium))
                .foregroundColor(.white.opacity(0.70))
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(Color.white.opacity(0.08))
                .cornerRadius(8)
            }

            Button {
                vm.verifyAndSaveApiKey()
            } label: {
                let isBlankEdit = vm.apiKeyInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && provider.readiness.isReady
                Text(vm.isVerifyingKey ? "验证中…" : (isBlankEdit ? "保存站点并打开" : "验证并启用"))
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundColor(.white)
                    .padding(.horizontal, 15)
                    .padding(.vertical, 7.5)
                    .background(vm.isVerifyingKey ? Color.gray.opacity(0.45) : primaryActionVermilion)
                    .cornerRadius(9)
            }
            .buttonStyle(.plain)
            .disabled(vm.isVerifyingKey)
        }
    }

    @ViewBuilder
    private var guidedSetupBody: some View {
        VStack(alignment: .leading, spacing: 10) {
            switch provider.readiness {
            case .needsSetup(let reason, let action):
                Text("当前状态：\(reason)")
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundColor(Color(red: 0.56, green: 0.78, blue: 0.99))

                if let note = vm.setupStatusMessage {
                    Text(note)
                        .font(.system(size: 11.5))
                        .foregroundColor(.white.opacity(0.75))
                }

                HStack(spacing: 8) {
                    Button {
                        vm.performSetupAction(action)
                    } label: {
                        Text(primarySetupButtonTitle(action))
                            .font(.system(size: 12.5, weight: .semibold))
                            .foregroundColor(.white)
                            .padding(.horizontal, 14)
                            .padding(.vertical, 8)
                            .background(primaryActionVermilion)
                            .cornerRadius(9)
                    }
                    .buttonStyle(.plain)

                    if action == .installClaude {
                        Button("查看官方文档 ↗") {
                            vm.openExternalPortal(urlString: "https://docs.anthropic.com/en/docs/claude-code/overview")
                        }
                        .buttonStyle(.plain)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundColor(.white.opacity(0.78))
                        .padding(.horizontal, 11)
                        .padding(.vertical, 8)
                        .background(Color.white.opacity(0.08))
                        .cornerRadius(9)
                    }

                    Spacer()

                    Button("重新检测") {
                        vm.recheckCurrentSetup()
                    }
                    .buttonStyle(.plain)
                    .font(.system(size: 11.5, weight: .medium))
                    .foregroundColor(.white.opacity(0.78))
                    .padding(.horizontal, 11)
                    .padding(.vertical, 8)
                    .background(Color.white.opacity(0.08))
                    .cornerRadius(9)
                }

            case .ready(let detail):
                Text("当前状态：\(detail)（已就绪）")
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundColor(Color(red: 0.35, green: 0.84, blue: 0.60))

                HStack(spacing: 8) {
                    if provider.id == "ollama" {
                        Button("拉取新模型 (qwen2.5-coder:7b)") {
                            vm.performSetupAction(.ollamaNoModels)
                        }
                        .buttonStyle(.plain)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundColor(.white.opacity(0.82))
                        .padding(.horizontal, 11)
                        .padding(.vertical, 7.5)
                        .background(Color.white.opacity(0.08))
                        .cornerRadius(9)
                    }

                    Spacer()

                    Button("立即打开 \(provider.commandName) ↗") {
                        vm.closeConfigSheet()
                        vm.triggerLaunch(provider)
                    }
                    .buttonStyle(.plain)
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundColor(.white)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 7.5)
                    .background(primaryActionVermilion)
                    .cornerRadius(9)
                }

            case .needsKey:
                EmptyView()
            }
        }
    }

    private func primarySetupButtonTitle(_ action: SetupActionKind) -> String {
        switch action {
        case .installClaude: return "一键在终端安装 Claude CLI"
        case .installAgy: return "查看 AGY 安装说明 ↗"
        case .installCodexBridge: return "查看 Codex 订阅说明 ↗"
        case .ollamaNotInstalled: return "前往官网下载 Ollama ↗"
        case .ollamaStopped: return "一键启动本机 Ollama"
        case .ollamaNoModels: return "一键下载推荐模型 (7B)"
        }
    }
}
