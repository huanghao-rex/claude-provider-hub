import AppKit
import Foundation

// MARK: - Domain Types

enum NetworkTag: Equatable {
    case cnDirect
    case needsProxy
    case offline

    var label: String {
        switch self {
        case .cnDirect: return "国内直连"
        case .needsProxy: return "需代理"
        case .offline: return "完全离线"
        }
    }
}

enum SetupActionKind: Equatable {
    case installClaude
    case installAgy
    case installCodexBridge
    case ollamaNotInstalled
    case ollamaStopped
    case ollamaNoModels
}

enum ProviderReadiness: Equatable {
    case ready(detail: String)
    case needsKey
    case needsSetup(reason: String, action: SetupActionKind)

    var isReady: Bool {
        if case .ready = self { return true }
        return false
    }

    var sortRank: Int {
        switch self {
        case .ready: return 0
        case .needsKey: return 1
        case .needsSetup: return 2
        }
    }
}

struct EndpointPreset: Identifiable, Equatable {
    let id: String
    let shortLabel: String
    let baseUrl: String
    let protocolType: String
    let defaultModel: String?
    let portalURL: String
    let billingURL: String?
    let networkTag: NetworkTag
    let keyPrefixHint: String
}

struct ProviderCatalogMeta {
    let displayName: String
    let tagline: String
    let accessModeLabel: String
    let antiMistakeHint: String
    let needsLightBackdrop: Bool
    let defaultPresetId: String
    let presets: [EndpointPreset]
    let supportsConfigSheet: Bool
}

struct ProviderGateway: Identifiable, Equatable {
    let id: String
    let rawName: String
    let displayName: String
    let tagline: String
    let accessModeLabel: String
    let antiMistakeHint: String
    let alias: String
    let auth: String
    let protocolType: String
    let baseUrl: String
    let defaultModel: String
    let keyEnv: String
    let altEnv: String
    let keySource: String
    let envKeySet: Bool
    let fileKeyExists: Bool
    let activePresetId: String?
    let presets: [EndpointPreset]
    let readiness: ProviderReadiness
    let needsLightBackdrop: Bool
    let supportsConfigSheet: Bool

    var commandName: String {
        alias.isEmpty ? "clhub \(id)" : alias
    }

    var isSubscriptionOrLocal: Bool {
        auth == "subscription" || auth == "local"
    }

    var activePreset: EndpointPreset? {
        if let activeId = activePresetId, let found = presets.first(where: { $0.id == activeId }) {
            return found
        }
        // Unconfigured providers default to their catalog default preset (China domestic direct for CN models)
        if !readiness.isReady,
           let defaultId = ClhubService.catalog[id]?.defaultPresetId,
           let defPreset = presets.first(where: { $0.id == defaultId }) {
            return defPreset
        }
        let cleanBase = baseUrl.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        if let byUrl = presets.first(where: { $0.baseUrl.trimmingCharacters(in: CharacterSet(charactersIn: "/")) == cleanBase }) {
            return byUrl
        }
        return presets.first
    }

    var networkTag: NetworkTag {
        activePreset?.networkTag ?? (auth == "local" ? .offline : .needsProxy)
    }
}

struct PrerequisiteStatus: Equatable {
    let claudeInstalled: Bool
    let clhubInstalled: Bool
    let claudePath: String?
    let clhubPath: String?

    var missingSummary: String? {
        if !claudeInstalled && !clhubInstalled {
            return "未检测到 claude 与 clhub 命令行，请先完成基础安装"
        }
        if !claudeInstalled {
            return "未检测到 Claude Code CLI（claude），点击查看一键安装"
        }
        if !clhubInstalled {
            return "未检测到 clhub 命令，请先运行 install.sh 安装"
        }
        return nil
    }
}

enum KeyVerificationOutcome: Equatable {
    case valid(note: String)
    case rateLimited(note: String)
    case authFailed(message: String, suggestedPreset: EndpointPreset?)
    case zeroBalance(message: String, billingURL: String?)
    case networkError(message: String, likelyNeedsProxy: Bool)
}

struct SanitizedKeyResult {
    let cleaned: String
    let autoSwitchPresetId: String?
    let infoNote: String?
    let warningNote: String?
    let validationError: String?
}

// MARK: - JSON Payloads

private struct ClhubListPayload: Decodable {
    let providers: [RawProvider]
}

private struct RawProvider: Decodable {
    let id: String
    let name: String
    let alias: String?
    let protocolType: String?
    let auth: String?
    let base_url: String?
    let default_model: String?
    let key_env: String?
    let alt_env: String?
    let key_configured: Bool?
    let key_source: String?
    let env_key_set: Bool?
    let file_key_exists: Bool?
    let endpoint_preset: String?
    let status_label: String?

    enum CodingKeys: String, CodingKey {
        case id, name, alias, auth, base_url, default_model, key_env, alt_env
        case key_configured, key_source, env_key_set, file_key_exists
        case endpoint_preset, status_label
        case protocolType = "protocol"
    }
}

private struct EndpointOverrideFile: Codable {
    let base_url: String
    let protocolType: String?
    let preset: String?
    let default_model: String?
    let updated_at: String?

    enum CodingKeys: String, CodingKey {
        case base_url, preset, default_model, updated_at
        case protocolType = "protocol"
    }
}

private struct OllamaTagsResponse: Decodable {
    struct ModelItem: Decodable {
        let name: String
    }
    let models: [ModelItem]?
}

// MARK: - ClhubService

enum ClhubService {
    private static func makeHTTPS(host: String, path: String, query: String? = nil, fragment: String? = nil) -> String {
        var comps = URLComponents()
        comps.scheme = "https"
        comps.host = host
        comps.path = path
        comps.query = query
        comps.fragment = fragment
        return comps.string ?? ""
    }

    static let preferredOrder: [String] = [
        "claude", "agy", "codex", "wenyuan_pool", "deepseek", "kimi", "zai", "qwen", "gemini", "ollama", "grok", "minimax", "mimo"
    ]

    static let catalog: [String: ProviderCatalogMeta] = [
        "claude": ProviderCatalogMeta(
            displayName: "Anthropic Claude",
            tagline: "官方原生订阅",
            accessModeLabel: "订阅直登",
            antiMistakeHint: "支持 Claude Pro/Max 账号直接登录；启动时会自动屏蔽杂余 API 环境变量，防止误扣按量余额。",
            needsLightBackdrop: false,
            defaultPresetId: "oauth",
            presets: [
                EndpointPreset(
                    id: "oauth",
                    shortLabel: "官方订阅登录",
                    baseUrl: "https://api.anthropic.com",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://docs.anthropic.com/en/docs/claude-code/overview",
                    billingURL: "https://claude.ai/upgrade",
                    networkTag: .needsProxy,
                    keyPrefixHint: ""
                )
            ],
            supportsConfigSheet: false
        ),
        "agy": ProviderCatalogMeta(
            displayName: "Google AGY",
            tagline: "Google 订阅主力",
            accessModeLabel: "订阅直登",
            antiMistakeHint: "免 API Key，自动复用本机已登录的 Google Antigravity（agy）订阅额度。",
            needsLightBackdrop: false,
            defaultPresetId: "local",
            presets: [
                EndpointPreset(
                    id: "local",
                    shortLabel: "本机 agy 订阅",
                    baseUrl: "http://127.0.0.1:58488",
                    protocolType: "local-process",
                    defaultModel: nil,
                    portalURL: "https://antigravity.google/",
                    billingURL: nil,
                    networkTag: .needsProxy,
                    keyPrefixHint: ""
                )
            ],
            supportsConfigSheet: false
        ),
        "codex": ProviderCatalogMeta(
            displayName: "OpenAI Codex",
            tagline: "推理与编程主力",
            accessModeLabel: "订阅直登",
            antiMistakeHint: "通过独立 clcd 桥复用 ChatGPT Plus/Pro 订阅额度，无需另买 OpenAI API Key。",
            needsLightBackdrop: true,
            defaultPresetId: "subscription",
            presets: [
                EndpointPreset(
                    id: "subscription",
                    shortLabel: "ChatGPT 订阅桥",
                    baseUrl: "https://chatgpt.com/backend-api/codex/responses",
                    protocolType: "subscription",
                    defaultModel: nil,
                    portalURL: "https://chatgpt.com/codex",
                    billingURL: nil,
                    networkTag: .needsProxy,
                    keyPrefixHint: ""
                )
            ],
            supportsConfigSheet: false
        ),
        "wenyuan_pool": ProviderCatalogMeta(
            displayName: "WenQuPool",
            tagline: "问渠算力池 · 折扣多模型备用池",
            accessModeLabel: "算力包 / 直连",
            antiMistakeHint: "默认走问渠算力池一键激活（pool.huanghao.ink）；也可切换到 66opc 自有折扣账号直连节点，均支持国内直连与订阅耗尽兜底。",
            needsLightBackdrop: false,
            defaultPresetId: "pool",
            presets: [
                EndpointPreset(
                    id: "pool",
                    shortLabel: "WenQuPool",
                    baseUrl: makeHTTPS(host: "pool.huanghao.ink", path: "/v1"),
                    protocolType: "openai-chat",
                    defaultModel: "claude-sonnet-4-5",
                    portalURL: makeHTTPS(host: "pool.huanghao.ink", path: "/account", fragment: "keys"),
                    billingURL: makeHTTPS(host: "pool.huanghao.ink", path: "/pricing", query: "utm_source=clhub&trigger=zero_balance"),
                    networkTag: .cnDirect,
                    keyPrefixHint: "wy-..."
                ),
                EndpointPreset(
                    id: "direct_66opc",
                    shortLabel: "66opc 直连",
                    baseUrl: makeHTTPS(host: "66opc.com", path: "/v1"),
                    protocolType: "openai-chat",
                    defaultModel: "claude-sonnet-4-5",
                    portalURL: makeHTTPS(host: "66opc.com", path: "/dashboard"),
                    billingURL: makeHTTPS(host: "66opc.com", path: "/models"),
                    networkTag: .cnDirect,
                    keyPrefixHint: "sk-..."
                ),
            ],
            supportsConfigSheet: true
        ),
        "deepseek": ProviderCatalogMeta(
            displayName: "DeepSeek",
            tagline: "高性价比全能",
            accessModeLabel: "开发者 API",
            antiMistakeHint: "仅支持开放平台 API Key（支持微信/支付宝小额充值）；网页免费版不能直接接入。",
            needsLightBackdrop: false,
            defaultPresetId: "default",
            presets: [
                EndpointPreset(
                    id: "default",
                    shortLabel: "官方直连",
                    baseUrl: "https://api.deepseek.com/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://platform.deepseek.com/api_keys",
                    billingURL: "https://platform.deepseek.com/top_up",
                    networkTag: .cnDirect,
                    keyPrefixHint: "sk-..."
                )
            ],
            supportsConfigSheet: true
        ),
        "kimi": ProviderCatalogMeta(
            displayName: "月之暗面 Kimi",
            tagline: "长文档与志愿资料",
            accessModeLabel: "包月 / API",
            antiMistakeHint: "支持 Kimi Code 会员订阅（sk-kimi- 开头，粘贴自动切订阅节点）与开放平台按量 API（国内/国际站不互通）。",
            needsLightBackdrop: false,
            defaultPresetId: "cn",
            presets: [
                EndpointPreset(
                    id: "cn",
                    shortLabel: "开放平台国内",
                    baseUrl: "https://api.moonshot.cn/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://platform.moonshot.cn/console/api-keys",
                    billingURL: "https://platform.moonshot.cn/console/pay",
                    networkTag: .cnDirect,
                    keyPrefixHint: "sk-..."
                ),
                EndpointPreset(
                    id: "coding",
                    shortLabel: "Kimi Code 订阅",
                    baseUrl: "https://api.kimi.com/coding",
                    protocolType: "anthropic",
                    defaultModel: "kimi-for-coding",
                    portalURL: "https://www.kimi.com/code/console",
                    billingURL: "https://www.kimi.com/code/console",
                    networkTag: .cnDirect,
                    keyPrefixHint: "sk-kimi-..."
                ),
                EndpointPreset(
                    id: "global",
                    shortLabel: "国际站 (kimi.ai)",
                    baseUrl: "https://api.moonshot.ai/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://platform.kimi.ai/console/api-keys",
                    billingURL: "https://platform.kimi.ai/console/pay",
                    networkTag: .needsProxy,
                    keyPrefixHint: "sk-..."
                ),
            ],
            supportsConfigSheet: true
        ),
        "zai": ProviderCatalogMeta(
            displayName: "智谱 GLM",
            tagline: "中文写作与规划",
            accessModeLabel: "包月 / API",
            antiMistakeHint: "支持 GLM Coding Plan 包月与按量 API；国内站 (bigmodel.cn) 与国际站 (z.ai) 密钥不互通。",
            needsLightBackdrop: false,
            defaultPresetId: "cn",
            presets: [
                EndpointPreset(
                    id: "cn",
                    shortLabel: "国内站 (bigmodel)",
                    baseUrl: "https://open.bigmodel.cn/api/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://bigmodel.cn/usercenter/proj-mgmt/apikeys",
                    billingURL: "https://bigmodel.cn/finance-center/subscribe-manage",
                    networkTag: .cnDirect,
                    keyPrefixHint: "智谱 API Key"
                ),
                EndpointPreset(
                    id: "global",
                    shortLabel: "国际站 (z.ai)",
                    baseUrl: "https://api.z.ai/api/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://z.ai/manage-apikey/apikey-list",
                    billingURL: "https://z.ai/subscribe",
                    networkTag: .needsProxy,
                    keyPrefixHint: "z.ai API Key"
                ),
            ],
            supportsConfigSheet: true
        ),
        "qwen": ProviderCatalogMeta(
            displayName: "通义千问",
            tagline: "中文稳定主力",
            accessModeLabel: "包月 / API",
            antiMistakeHint: "支持百炼 Coding Plan 包月（sk-sp- 开头，粘贴会自动切协议）与普通按量 API（sk- 开头）。",
            needsLightBackdrop: false,
            defaultPresetId: "cn_api",
            presets: [
                EndpointPreset(
                    id: "cn_api",
                    shortLabel: "国内按量",
                    baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    protocolType: "openai-chat",
                    defaultModel: nil,
                    portalURL: "https://bailian.console.aliyun.com/?apiKey=1#/api-key",
                    billingURL: "https://billing-cost.console.aliyun.com/",
                    networkTag: .cnDirect,
                    keyPrefixHint: "sk-..."
                ),
                EndpointPreset(
                    id: "cn_coding",
                    shortLabel: "Coding Plan 包月",
                    baseUrl: "https://coding.dashscope.aliyuncs.com/apps/anthropic",
                    protocolType: "anthropic",
                    defaultModel: "qwen3.7-plus",
                    portalURL: "https://bailian.console.aliyun.com/?tab=coding-plan#/efm/detail",
                    billingURL: "https://bailian.console.aliyun.com/?tab=coding-plan#/efm/detail",
                    networkTag: .cnDirect,
                    keyPrefixHint: "sk-sp-..."
                ),
                EndpointPreset(
                    id: "intl_coding",
                    shortLabel: "国际 Coding Plan",
                    baseUrl: "https://coding-intl.dashscope.aliyuncs.com/apps/anthropic",
                    protocolType: "anthropic",
                    defaultModel: "qwen3.7-plus",
                    portalURL: "https://modelstudio.console.alibabacloud.com/",
                    billingURL: nil,
                    networkTag: .needsProxy,
                    keyPrefixHint: "sk-sp-..."
                ),
            ],
            supportsConfigSheet: true
        ),
        "minimax": ProviderCatalogMeta(
            displayName: "MiniMax",
            tagline: "极速轻量对话",
            accessModeLabel: "包月 / API",
            antiMistakeHint: "支持 Coding Plan 包月与按量 API；中国大陆站与国际站域名及密钥各自独立。",
            needsLightBackdrop: false,
            defaultPresetId: "cn",
            presets: [
                EndpointPreset(
                    id: "cn",
                    shortLabel: "中国大陆站",
                    baseUrl: "https://api.minimaxi.com/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://platform.minimaxi.com/user-center/basic-information/interface-key",
                    billingURL: "https://platform.minimaxi.com/user-center/payment/balance",
                    networkTag: .cnDirect,
                    keyPrefixHint: "MiniMax API Key"
                ),
                EndpointPreset(
                    id: "global",
                    shortLabel: "国际站 (minimax.io)",
                    baseUrl: "https://api.minimax.io/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://platform.minimax.io/user-center/basic-information/interface-key",
                    billingURL: "https://platform.minimax.io/user-center/payment/balance",
                    networkTag: .needsProxy,
                    keyPrefixHint: "MiniMax API Key"
                ),
            ],
            supportsConfigSheet: true
        ),
        "mimo": ProviderCatalogMeta(
            displayName: "小米 MiMo",
            tagline: "轻量推理网关",
            accessModeLabel: "包月 / API",
            antiMistakeHint: "支持 Token Plan 包月（tp-/ttp- 开头，粘贴会自动切包月节点）与按量 API（sk- 开头）。",
            needsLightBackdrop: false,
            defaultPresetId: "api",
            presets: [
                EndpointPreset(
                    id: "api",
                    shortLabel: "按量 API",
                    baseUrl: "https://api.xiaomimimo.com/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://platform.xiaomimimo.com/#/console/api-keys",
                    billingURL: "https://platform.xiaomimimo.com/",
                    networkTag: .cnDirect,
                    keyPrefixHint: "sk-..."
                ),
                EndpointPreset(
                    id: "token_plan_cn",
                    shortLabel: "Token Plan 国内",
                    baseUrl: "https://token-plan-cn.xiaomimimo.com/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://platform.xiaomimimo.com/#/console/api-keys",
                    billingURL: "https://platform.xiaomimimo.com/",
                    networkTag: .cnDirect,
                    keyPrefixHint: "tp-... / ttp-..."
                ),
                EndpointPreset(
                    id: "token_plan_sgp",
                    shortLabel: "Token Plan 海外",
                    baseUrl: "https://token-plan-sgp.xiaomimimo.com/anthropic",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://platform.xiaomimimo.com/#/console/api-keys",
                    billingURL: "https://platform.xiaomimimo.com/",
                    networkTag: .needsProxy,
                    keyPrefixHint: "tp-... / ttp-..."
                ),
            ],
            supportsConfigSheet: true
        ),
        "gemini": ProviderCatalogMeta(
            displayName: "Google Gemini",
            tagline: "多模态与检索",
            accessModeLabel: "开发者 API",
            antiMistakeHint: "AI Studio 可免费领 API Key（高频易限流）；网页 Google AI Pro 订阅不直接转成无限 API。",
            needsLightBackdrop: false,
            defaultPresetId: "default",
            presets: [
                EndpointPreset(
                    id: "default",
                    shortLabel: "Google AI Studio",
                    baseUrl: "https://generativelanguage.googleapis.com/v1beta/openai",
                    protocolType: "openai-chat",
                    defaultModel: nil,
                    portalURL: "https://aistudio.google.com/apikey",
                    billingURL: "https://aistudio.google.com/apikey",
                    networkTag: .needsProxy,
                    keyPrefixHint: "AIza..."
                )
            ],
            supportsConfigSheet: true
        ),
        "grok": ProviderCatalogMeta(
            displayName: "xAI Grok",
            tagline: "实时资讯与洞察",
            accessModeLabel: "开发者 API",
            antiMistakeHint: "仅支持 xAI Console 开发者 API Key（xai- 开头）；X Premium / SuperGrok 网页会员不通用。",
            needsLightBackdrop: false,
            defaultPresetId: "default",
            presets: [
                EndpointPreset(
                    id: "default",
                    shortLabel: "xAI Console",
                    baseUrl: "https://api.x.ai/v1",
                    protocolType: "openai-chat",
                    defaultModel: nil,
                    portalURL: "https://console.x.ai/",
                    billingURL: "https://console.x.ai/team/default/billing",
                    networkTag: .needsProxy,
                    keyPrefixHint: "xai-..."
                )
            ],
            supportsConfigSheet: true
        ),
        "ollama": ProviderCatalogMeta(
            displayName: "本地 Ollama",
            tagline: "完全离线私密",
            accessModeLabel: "本机免费",
            antiMistakeHint: "无需账号和联网，直接在自己电脑上运行开源模型（需先启动 Ollama 并下载至少 1 个模型）。",
            needsLightBackdrop: false,
            defaultPresetId: "local",
            presets: [
                EndpointPreset(
                    id: "local",
                    shortLabel: "本机 11434 端口",
                    baseUrl: "http://127.0.0.1:11434",
                    protocolType: "anthropic",
                    defaultModel: nil,
                    portalURL: "https://ollama.com/download",
                    billingURL: nil,
                    networkTag: .offline,
                    keyPrefixHint: ""
                )
            ],
            supportsConfigSheet: true
        ),
    ]

    // MARK: - Binary & Environment Probes

    static func findExecutable(named name: String, extraPaths: [String] = []) -> String? {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        var candidates = extraPaths + [
            "\(home)/.local/bin/\(name)",
            "/opt/homebrew/bin/\(name)",
            "/usr/local/bin/\(name)",
            "/usr/bin/\(name)",
        ]
        if let pathEnv = ProcessInfo.processInfo.environment["PATH"] {
            for dir in pathEnv.split(separator: ":") {
                candidates.append("\(dir)/\(name)")
            }
        }
        var seen = Set<String>()
        for path in candidates where seen.insert(path).inserted {
            if FileManager.default.isExecutableFile(atPath: path) {
                return path
            }
        }
        return nil
    }

    static func checkPrerequisites() -> PrerequisiteStatus {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let claude = findExecutable(named: "claude")
        let clhub = findExecutable(
            named: "clhub",
            extraPaths: ["\(home)/Developer/claude-provider-hub/clhub"]
        )
        return PrerequisiteStatus(
            claudeInstalled: claude != nil,
            clhubInstalled: clhub != nil,
            claudePath: claude,
            clhubPath: clhub
        )
    }

    static func isIndependentClcdInstalled() -> Bool {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        guard let clcdPath = findExecutable(named: "clcd") else { return false }
        let clcdReal = URL(fileURLWithPath: clcdPath).resolvingSymlinksInPath().path
        let clhubCandidates = [
            findExecutable(named: "clhub"),
            "\(home)/Developer/claude-provider-hub/clhub",
        ].compactMap { $0 }
        for ch in clhubCandidates where FileManager.default.fileExists(atPath: ch) {
            let chReal = URL(fileURLWithPath: ch).resolvingSymlinksInPath().path
            if clcdReal == chReal {
                return false
            }
        }
        return true
    }

    static func isOllamaInstalled() -> Bool {
        if FileManager.default.fileExists(atPath: "/Applications/Ollama.app") {
            return true
        }
        return findExecutable(named: "ollama") != nil
    }

    /// Synchronous fast probe for Ollama (called on background queue, bypasses any HTTP proxy!).
    static func probeOllamaStatus(baseUrl: String = "http://127.0.0.1:11434") -> ProviderReadiness {
        let installed = isOllamaInstalled()
        let clean = baseUrl.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard let url = URL(string: "\(clean)/api/tags") else {
            return installed
                ? .needsSetup(reason: "Ollama 未启动", action: .ollamaStopped)
                : .needsSetup(reason: "未安装 Ollama", action: .ollamaNotInstalled)
        }

        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 0.85
        cfg.timeoutIntervalForResource = 1.1
        cfg.connectionProxyDictionary = [:] // Never send localhost through Clash/Surge proxy!
        let session = URLSession(configuration: cfg)

        let sema = DispatchSemaphore(value: 0)
        var result: ProviderReadiness = installed
            ? .needsSetup(reason: "Ollama 未启动", action: .ollamaStopped)
            : .needsSetup(reason: "未安装 Ollama", action: .ollamaNotInstalled)

        let task = session.dataTask(with: url) { data, resp, err in
            defer { sema.signal() }
            guard err == nil, let http = resp as? HTTPURLResponse, (200..<300).contains(http.statusCode), let data = data else {
                return
            }
            if let decoded = try? JSONDecoder().decode(OllamaTagsResponse.self, from: data) {
                let count = decoded.models?.count ?? 0
                if count > 0 {
                    result = .ready(detail: "本机 \(count) 个模型")
                } else {
                    result = .needsSetup(reason: "未下载模型", action: .ollamaNoModels)
                }
            } else {
                result = .ready(detail: "本机已运行")
            }
        }
        task.resume()
        _ = sema.wait(timeout: .now() + 1.2)
        session.invalidateAndCancel()
        return result
    }

    // MARK: - Provider Loading

    static func loadProvidersFast() -> [ProviderGateway] {
        let rawList = fallbackFromLocalJSON()
        return buildGateways(rawList, checkKeyFilesLocally: true, probeOllamaLive: false)
    }

    static func loadProvidersLive() -> [ProviderGateway] {
        let rawList = fetchViaClhubCLI() ?? fallbackFromLocalJSON()
        return buildGateways(rawList, checkKeyFilesLocally: false, probeOllamaLive: true)
    }

    private static func readEndpointOverride(providerId: String) -> EndpointOverrideFile? {
        let epPath = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".config/clhub/endpoints/\(providerId).json")
        guard let data = try? Data(contentsOf: epPath),
              let doc = try? JSONDecoder().decode(EndpointOverrideFile.self, from: data),
              !doc.base_url.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return nil
        }
        return doc
    }

    private static func buildGateways(
        _ rawList: [RawProvider],
        checkKeyFilesLocally: Bool,
        probeOllamaLive: Bool
    ) -> [ProviderGateway] {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let keysDir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/clhub/keys")
        let oldKeysDir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/clagy/keys")
        let env = ProcessInfo.processInfo.environment

        let agyInstalled = findExecutable(named: "agy") != nil
        let clcdInstalled = isIndependentClcdInstalled()
        let claudeInstalled = findExecutable(named: "claude") != nil

        var mapped: [ProviderGateway] = rawList.map { r in
            let meta = catalog[r.id]
            let overrideDoc = readEndpointOverride(providerId: r.id)
            let alias = (r.alias ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let auth = r.auth ?? "api"
            let baseUrl = overrideDoc?.base_url ?? (r.base_url ?? "")
            let proto = overrideDoc?.protocolType ?? (r.protocolType ?? "anthropic")
            let defaultModel = overrideDoc?.default_model ?? (r.default_model ?? "")
            let keyEnv = r.key_env ?? ""
            let altEnv = r.alt_env ?? ""

            let keyPath = keysDir.appendingPathComponent(r.id).path
            let oldKeyPath = oldKeysDir.appendingPathComponent(r.id).path
            let localFileExists = (FileManager.default.fileExists(atPath: keyPath) && ((try? FileManager.default.attributesOfItem(atPath: keyPath)[.size] as? Int) ?? 0) > 0)
                || (FileManager.default.fileExists(atPath: oldKeyPath) && ((try? FileManager.default.attributesOfItem(atPath: oldKeyPath)[.size] as? Int) ?? 0) > 0)

            let fileKeyExists = r.file_key_exists ?? localFileExists
            let envKeySet = r.env_key_set ?? ((!keyEnv.isEmpty && !(env[keyEnv] ?? "").isEmpty) || (!altEnv.isEmpty && !(env[altEnv] ?? "").isEmpty))
            let keySource: String = {
                if let src = r.key_source, !checkKeyFilesLocally { return src }
                if auth == "subscription" || auth == "local" { return auth }
                if envKeySet { return "env:\(!keyEnv.isEmpty && !(env[keyEnv] ?? "").isEmpty ? keyEnv : altEnv)" }
                if localFileExists { return "file:\(keyPath)" }
                return "missing"
            }()

            // Real readiness determination — ZERO fake green lights!
            let readiness: ProviderReadiness
            switch r.id {
            case "agy":
                readiness = agyInstalled
                    ? .ready(detail: "agy 订阅已就绪")
                    : .needsSetup(reason: "未检测到 agy 客户端", action: .installAgy)
            case "codex":
                readiness = clcdInstalled
                    ? .ready(detail: "clcd 订阅桥已就绪")
                    : .needsSetup(reason: "未安装独立 clcd 桥", action: .installCodexBridge)
            case "ollama":
                if probeOllamaLive {
                    readiness = probeOllamaStatus(baseUrl: baseUrl.isEmpty ? "http://127.0.0.1:11434" : baseUrl)
                } else {
                    readiness = isOllamaInstalled()
                        ? .needsSetup(reason: "正在检测本机服务…", action: .ollamaStopped)
                        : .needsSetup(reason: "未安装 Ollama", action: .ollamaNotInstalled)
                }
            default:
                let hasKey = (!checkKeyFilesLocally ? (r.key_configured ?? false) : false) || fileKeyExists || envKeySet
                if hasKey {
                    let presetLabel = overrideDoc?.preset.flatMap { pid in
                        meta?.presets.first(where: { $0.id == pid })?.shortLabel
                    }
                    readiness = .ready(detail: presetLabel ?? "已配置")
                } else {
                    readiness = .needsKey
                }
            }

            return ProviderGateway(
                id: r.id,
                rawName: r.name,
                displayName: meta?.displayName ?? r.name,
                tagline: meta?.tagline ?? (defaultModel.isEmpty ? r.id : defaultModel),
                accessModeLabel: meta?.accessModeLabel ?? (auth == "api" ? "开发者 API" : "本地订阅"),
                antiMistakeHint: meta?.antiMistakeHint ?? "填入对应开放平台 API Key 后即可使用。",
                alias: alias.isEmpty ? "clhub \(r.id)" : alias,
                auth: auth,
                protocolType: proto,
                baseUrl: baseUrl,
                defaultModel: defaultModel,
                keyEnv: keyEnv,
                altEnv: altEnv,
                keySource: keySource,
                envKeySet: envKeySet,
                fileKeyExists: fileKeyExists,
                activePresetId: overrideDoc?.preset ?? r.endpoint_preset,
                presets: meta?.presets ?? [],
                readiness: readiness,
                needsLightBackdrop: meta?.needsLightBackdrop ?? false,
                supportsConfigSheet: meta?.supportsConfigSheet ?? (auth == "api")
            )
        }

        if !mapped.contains(where: { $0.id == "claude" }), let cMeta = catalog["claude"] {
            let readiness: ProviderReadiness = claudeInstalled
                ? .ready(detail: "原生 CLI 已就绪")
                : .needsSetup(reason: "未安装 claude CLI", action: .installClaude)
            mapped.insert(
                ProviderGateway(
                    id: "claude",
                    rawName: "Anthropic Claude",
                    displayName: cMeta.displayName,
                    tagline: cMeta.tagline,
                    accessModeLabel: cMeta.accessModeLabel,
                    antiMistakeHint: cMeta.antiMistakeHint,
                    alias: "claude",
                    auth: "subscription",
                    protocolType: "anthropic",
                    baseUrl: "https://api.anthropic.com",
                    defaultModel: "claude-native",
                    keyEnv: "",
                    altEnv: "",
                    keySource: "subscription",
                    envKeySet: !(env["ANTHROPIC_API_KEY"] ?? "").isEmpty,
                    fileKeyExists: false,
                    activePresetId: "oauth",
                    presets: cMeta.presets,
                    readiness: readiness,
                    needsLightBackdrop: false,
                    supportsConfigSheet: false
                ),
                at: 0
            )
        }

        // Preserve user's familiar ordering: Ready first -> Needs Key -> Needs Setup; tie-break by preferredOrder
        _ = home
        return mapped.sorted { a, b in
            if a.readiness.sortRank != b.readiness.sortRank {
                return a.readiness.sortRank < b.readiness.sortRank
            }
            let ia = preferredOrder.firstIndex(of: a.id) ?? 999
            let ib = preferredOrder.firstIndex(of: b.id) ?? 999
            return ia < ib
        }
    }

    private static func fetchViaClhubCLI() -> [RawProvider]? {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let candidates = [
            "\(home)/.local/bin/clhub",
            "\(home)/Developer/claude-provider-hub/clhub",
        ]
        guard let clhubBin = candidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) }) else {
            return nil
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/zsh")
        proc.arguments = ["-lc", "'\(clhubBin)' list --json 2>/dev/null"]
        let pipe = Pipe()
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
            let deadline = Date().addingTimeInterval(3.0)
            while proc.isRunning && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.05)
            }
            if proc.isRunning {
                proc.terminate()
                return nil
            }
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            guard proc.terminationStatus == 0, !data.isEmpty else { return nil }
            let payload = try JSONDecoder().decode(ClhubListPayload.self, from: data)
            return payload.providers
        } catch {
            return nil
        }
    }

    private static func fallbackFromLocalJSON() -> [RawProvider] {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let paths = [
            Bundle.main.path(forResource: "providers", ofType: "json"),
            "\(home)/Developer/claude-provider-hub/providers.json",
        ].compactMap { $0 }

        for p in paths {
            if let data = FileManager.default.contents(atPath: p),
               let payload = try? JSONDecoder().decode(ClhubListPayload.self, from: data) {
                return payload.providers
            }
        }
        return []
    }

    // MARK: - Key Sanitization & Prefix Auto-Routing

    static func sanitizeApiKey(_ raw: String, for providerId: String, currentPresetId: String) -> SanitizedKeyResult {
        var text = raw
            .replacingOccurrences(of: "\u{200B}", with: "")
            .replacingOccurrences(of: "\u{FEFF}", with: "")
            .trimmingCharacters(in: .whitespacesAndNewlines)

        // Strip `export KEY_NAME=...` or `KEY_NAME=...`
        if let range = text.range(of: #"^(?:export\s+)?[A-Z0-9_]{3,40}\s*=\s*"#, options: .regularExpression) {
            text = String(text[range.upperBound...]).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        // Strip surrounding quotes (straight or smart)
        let quoteChars = CharacterSet(charactersIn: "\"'`“”‘’")
        text = text.trimmingCharacters(in: quoteChars).trimmingCharacters(in: .whitespacesAndNewlines)

        // Strip `Authorization: Bearer ` or `Bearer `
        if let range = text.range(of: #"^(?:Authorization\s*:\s*)?Bearer\s+"#, options: [.regularExpression, .caseInsensitive]) {
            text = String(text[range.upperBound...]).trimmingCharacters(in: .whitespacesAndNewlines)
        }

        // Remove accidental line breaks / spaces copied across wrapped lines
        text = text.components(separatedBy: .whitespacesAndNewlines).joined()

        guard !text.isEmpty else {
            return SanitizedKeyResult(cleaned: "", autoSwitchPresetId: nil, infoNote: nil, warningNote: nil, validationError: "请先粘贴 API Key")
        }

        // Reject non-ASCII or control chars
        let allPrintableASCII = text.unicodeScalars.allSatisfy { $0.value >= 0x21 && $0.value <= 0x7E }
        guard allPrintableASCII else {
            return SanitizedKeyResult(
                cleaned: text,
                autoSwitchPresetId: nil,
                infoNote: nil,
                warningNote: nil,
                validationError: "密钥包含中文或非法字符，请重新从官网复制完整 API Key"
            )
        }

        if text.count < 12 {
            return SanitizedKeyResult(
                cleaned: text,
                autoSwitchPresetId: nil,
                infoNote: nil,
                warningNote: nil,
                validationError: "密钥长度过短，看起来没有复制完整"
            )
        }

        var autoSwitch: String? = nil
        var infoNote: String? = nil
        var warningNote: String? = nil

        // Auto-route Kimi Code subscription (`sk-kimi-`) vs standard Moonshot platform (`sk-`)
        if providerId == "kimi" {
            if text.hasPrefix("sk-kimi-") && currentPresetId != "coding" {
                autoSwitch = "coding"
                infoNote = "检测到 sk-kimi- 前缀，已自动切换至「Kimi Code 订阅」节点"
            } else if text.hasPrefix("sk-") && !text.hasPrefix("sk-kimi-") && currentPresetId == "coding" {
                warningNote = "普通 sk- 密钥通常是开放平台按量 API，如验证 401 请切回「开放平台国内」"
            }
        }

        // Auto-route Qwen Coding Plan (`sk-sp-`) vs Pay-As-You-Go (`sk-`)
        if providerId == "qwen" {
            if text.hasPrefix("sk-sp-") && currentPresetId == "cn_api" {
                autoSwitch = "cn_coding"
                infoNote = "检测到 sk-sp- 前缀，已自动切换至「Coding Plan 包月」协议"
            } else if text.hasPrefix("sk-") && !text.hasPrefix("sk-sp-") && (currentPresetId == "cn_coding" || currentPresetId == "intl_coding") {
                warningNote = "普通 sk- 密钥通常是按量 API，如验证 401 请切回「国内按量」"
            }
        }

        // Auto-route WenQuPool (`wy-`) vs direct 66opc (`sk-`)
        if providerId == "wenyuan_pool" {
            if text.hasPrefix("wy-") && currentPresetId != "pool" {
                autoSwitch = "pool"
                infoNote = "检测到 wy- 算力池密钥，已自动切换至「WenQuPool · 问渠算力池」节点"
            }
        }

        // Auto-route MiMo Token Plan (`tp-` / `ttp-`) vs Pay-As-You-Go (`sk-`)
        if providerId == "mimo" {
            if (text.hasPrefix("tp-") || text.hasPrefix("ttp-")) && currentPresetId == "api" {
                autoSwitch = "token_plan_cn"
                infoNote = "检测到 Token Plan 密钥，已自动切换至「Token Plan 国内」集群"
            } else if text.hasPrefix("sk-") && (currentPresetId == "token_plan_cn" || currentPresetId == "token_plan_sgp") {
                autoSwitch = "api"
                infoNote = "检测到 sk- 按量密钥，已自动切换至「按量 API」节点"
            }
        }

        // Gentle cross-provider typo guard
        if text.hasPrefix("xai-") && providerId != "grok" {
            warningNote = "提示：xai- 开头通常是 xAI Grok 的密钥，请确认没有选错网关"
        } else if text.hasPrefix("AIza") && providerId != "gemini" {
            warningNote = "提示：AIza 开头通常是 Google Gemini 的密钥，请确认没有选错网关"
        } else if text.hasPrefix("sk-ant-") && providerId != "claude" {
            warningNote = "提示：sk-ant- 开头是 Anthropic 官方密钥，请确认没有选错网关"
        }

        return SanitizedKeyResult(
            cleaned: text,
            autoSwitchPresetId: autoSwitch,
            infoNote: infoNote,
            warningNote: warningNote,
            validationError: nil
        )
    }

    // MARK: - Live Pre-Save Key Probe

    static func verifyApiKey(
        provider: ProviderGateway,
        preset: EndpointPreset,
        cleanedKey: String,
        completion: @escaping (KeyVerificationOutcome) -> Void
    ) {
        let base = preset.baseUrl.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        let isAnthropic = (preset.protocolType == "anthropic")
        let modelsUrlStr = isAnthropic ? "\(base)/v1/models" : "\(base)/models"
        guard let modelsUrl = URL(string: modelsUrlStr) else {
            completion(.networkError(message: "节点地址格式异常", likelyNeedsProxy: false))
            return
        }

        var req = URLRequest(url: modelsUrl)
        req.httpMethod = "GET"
        req.timeoutInterval = 8.0
        req.setValue("Bearer \(cleanedKey)", forHTTPHeaderField: "Authorization")
        if isAnthropic {
            req.setValue(cleanedKey, forHTTPHeaderField: "x-api-key")
            req.setValue("2023-06-01", forHTTPHeaderField: "anthropic-version")
        }

        URLSession.shared.dataTask(with: req) { data, resp, err in
            if let err = err {
                completion(mapNetworkError(err, preset: preset))
                return
            }
            guard let http = resp as? HTTPURLResponse else {
                completion(.networkError(message: "未收到有效响应", likelyNeedsProxy: preset.networkTag == .needsProxy))
                return
            }
            let bodyText = data.flatMap { String(data: $0, encoding: .utf8) } ?? ""

            if (200..<300).contains(http.statusCode) {
                completion(.valid(note: "连接与密钥验证通过"))
                return
            }

            // Many Anthropic-compatible gateways (DeepSeek / Zhipu / MiniMax / Qwen Coding Plan / MiMo)
            // do not implement GET /v1/models and return 404 or 405; verify via minimal POST /v1/messages.
            if isAnthropic && (http.statusCode == 404 || http.statusCode == 405) {
                verifyAnthropicMessagesFallback(provider: provider, preset: preset, cleanedKey: cleanedKey, completion: completion)
                return
            }

            completion(interpretHTTPStatus(http.statusCode, body: bodyText, provider: provider, preset: preset))
        }.resume()
    }

    private static func verifyAnthropicMessagesFallback(
        provider: ProviderGateway,
        preset: EndpointPreset,
        cleanedKey: String,
        completion: @escaping (KeyVerificationOutcome) -> Void
    ) {
        let base = preset.baseUrl.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard let url = URL(string: "\(base)/v1/messages") else {
            completion(.networkError(message: "节点地址格式异常", likelyNeedsProxy: false))
            return
        }
        let testModel = preset.defaultModel ?? (provider.defaultModel.isEmpty ? "claude-3-5-sonnet-20241022" : provider.defaultModel)
        let payload: [String: Any] = [
            "model": testModel,
            "max_tokens": 1,
            "messages": [["role": "user", "content": "hi"]],
        ]

        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 10.0
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("2023-06-01", forHTTPHeaderField: "anthropic-version")
        req.setValue(cleanedKey, forHTTPHeaderField: "x-api-key")
        req.setValue("Bearer \(cleanedKey)", forHTTPHeaderField: "Authorization")
        req.httpBody = try? JSONSerialization.data(withJSONObject: payload)

        URLSession.shared.dataTask(with: req) { data, resp, err in
            if let err = err {
                completion(mapNetworkError(err, preset: preset))
                return
            }
            guard let http = resp as? HTTPURLResponse else {
                completion(.networkError(message: "未收到有效响应", likelyNeedsProxy: preset.networkTag == .needsProxy))
                return
            }
            let bodyText = data.flatMap { String(data: $0, encoding: .utf8) } ?? ""
            if (200..<300).contains(http.statusCode) {
                completion(.valid(note: "连接与密钥验证通过"))
                return
            }
            // A 400 on model name after passing auth means the API key itself was accepted!
            if http.statusCode == 400 {
                let low = bodyText.lowercased()
                if low.contains("balance") || low.contains("quota") || low.contains("insufficient") || bodyText.contains("余额") {
                    completion(.zeroBalance(message: "密钥有效，但账号余额不足，请先充值再使用", billingURL: preset.billingURL))
                    return
                }
                if low.contains("api key") || low.contains("unauthorized") || low.contains("invalid_key") || low.contains("authentication") {
                    completion(makeAuthFailure(provider: provider, preset: preset))
                    return
                }
                completion(.valid(note: "密钥已通过鉴权（模型列表将在启动后自动同步）"))
                return
            }
            completion(interpretHTTPStatus(http.statusCode, body: bodyText, provider: provider, preset: preset))
        }.resume()
    }

    private static func interpretHTTPStatus(
        _ status: Int,
        body: String,
        provider: ProviderGateway,
        preset: EndpointPreset
    ) -> KeyVerificationOutcome {
        let low = body.lowercased()
        if status == 402 || low.contains("insufficient_balance") || low.contains("insufficient quota") || body.contains("余额不足") {
            return .zeroBalance(
                message: "密钥有效，但账号余额为 0，请先小额充值（如 10 元）再试",
                billingURL: preset.billingURL ?? preset.portalURL
            )
        }
        if status == 401 || status == 403 {
            return makeAuthFailure(provider: provider, preset: preset)
        }
        if status == 429 {
            return .rateLimited(note: "密钥有效，当前接口触发限流（已可直接保存使用）")
        }
        return .networkError(
            message: "服务器返回 HTTP \(status)，请确认网络或节点设置",
            likelyNeedsProxy: preset.networkTag == .needsProxy
        )
    }

    private static func makeAuthFailure(provider: ProviderGateway, preset: EndpointPreset) -> KeyVerificationOutcome {
        // Suggest an alternate regional/plan preset when available
        let altPreset = provider.presets.first(where: { $0.id != preset.id })
        if let alt = altPreset {
            return .authFailed(
                message: "密钥被当前站点拒绝 (401)：可能是选错了站点或套餐，试试切换到「\(alt.shortLabel)」",
                suggestedPreset: alt
            )
        }
        return .authFailed(
            message: "密钥验证未通过 (401/403)，请确认复制完整且属于开放平台 API Key",
            suggestedPreset: nil
        )
    }

    private static func mapNetworkError(_ err: Error, preset: EndpointPreset) -> KeyVerificationOutcome {
        let ns = err as NSError
        let hint: String
        if preset.networkTag == .needsProxy {
            hint = "连不上该站点，此模型需先开启代理后再点重试"
        } else if ns.code == NSURLErrorTimedOut {
            hint = "连接超时，请检查网络或代理设置后重试"
        } else {
            hint = "网络请求失败：\(ns.localizedDescription)"
        }
        return .networkError(message: hint, likelyNeedsProxy: preset.networkTag == .needsProxy)
    }

    // MARK: - Persistence (Keys + Endpoints)

    static func saveApiKey(providerId: String, cleanedKey: String) throws {
        let trimmed = cleanedKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw NSError(domain: "ClhubDial", code: 1, userInfo: [NSLocalizedDescriptionKey: "密钥不能为空"])
        }
        let home = FileManager.default.homeDirectoryForCurrentUser
        let configDir = home.appendingPathComponent(".config/clhub", isDirectory: true)
        let keysDir = configDir.appendingPathComponent("keys", isDirectory: true)
        try FileManager.default.createDirectory(at: keysDir, withIntermediateDirectories: true)
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: configDir.path)
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: keysDir.path)

        let keyFile = keysDir.appendingPathComponent(providerId)
        try (trimmed + "\n").write(to: keyFile, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: keyFile.path)
    }

    static func saveEndpointPreset(providerId: String, preset: EndpointPreset) throws {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let configDir = home.appendingPathComponent(".config/clhub", isDirectory: true)
        let epDir = configDir.appendingPathComponent("endpoints", isDirectory: true)
        try FileManager.default.createDirectory(at: epDir, withIntermediateDirectories: true)
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: configDir.path)
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: epDir.path)

        let iso = ISO8601DateFormatter().string(from: Date())
        let doc = EndpointOverrideFile(
            base_url: preset.baseUrl,
            protocolType: preset.protocolType,
            preset: preset.id,
            default_model: preset.defaultModel,
            updated_at: iso
        )
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        let data = try encoder.encode(doc)
        let target = epDir.appendingPathComponent("\(providerId).json")
        try data.write(to: target, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: target.path)
    }

    // MARK: - Assets & Launching

    static func loadLogoImage(for providerId: String) -> NSImage? {
        if let url = Bundle.main.url(forResource: providerId, withExtension: "png", subdirectory: "Providers"),
           let img = NSImage(contentsOf: url) {
            return img
        }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let devPath = "\(home)/Developer/claude-provider-hub/macos/Resources/Providers/\(providerId).png"
        return NSImage(contentsOfFile: devPath)
    }

    private static func shellSingleQuote(_ value: String) -> String {
        return "'" + value.replacingOccurrences(of: "'", with: "'\"'\"'") + "'"
    }

    static func resolveLaunchShellCommand(provider: ProviderGateway, workingDir: String) -> String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let aliasPath = "\(home)/.local/bin/\(provider.alias)"
        let clhubPath = "\(home)/.local/bin/clhub"
        let repoClhubPath = "\(home)/Developer/claude-provider-hub/clhub"
        let cleanDir = workingDir.isEmpty ? home : workingDir

        if provider.id == "claude" {
            // Unset stray API env vars so native Claude Pro/Max subscription is never silently billed as API credits!
            let claudeBin = findExecutable(named: "claude") ?? "claude"
            let cmd = (claudeBin == "claude" || claudeBin.hasPrefix("\(home)/.local/bin/")) ? "claude" : shellSingleQuote(claudeBin)
            return "cd \(shellSingleQuote(cleanDir)) && env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN -u ANTHROPIC_BASE_URL \(cmd)"
        }

        let cmdPart: String
        if !provider.alias.contains(" "), FileManager.default.isExecutableFile(atPath: aliasPath) {
            cmdPart = provider.alias
        } else if FileManager.default.isExecutableFile(atPath: clhubPath) {
            cmdPart = "clhub \(provider.id)"
        } else if FileManager.default.isExecutableFile(atPath: repoClhubPath) {
            cmdPart = "\(shellSingleQuote(repoClhubPath)) \(provider.id)"
        } else {
            cmdPart = provider.commandName
        }

        // If user saved a key file via clhub.app, prefer it over any stale .zshrc env var
        let envPrefix = (provider.auth == "api" && provider.fileKeyExists) ? "CLHUB_PREFER_SAVED_KEY=1 " : ""
        return "cd \(shellSingleQuote(cleanDir)) && \(envPrefix)\(cmdPart)"
    }

    static func launchInTerminal(provider: ProviderGateway, workingDir: String) {
        let shellCmd = resolveLaunchShellCommand(provider: provider, workingDir: workingDir)
        runCommandInTerminal(shellCmd, tag: provider.id)
    }

    static func runCommandInTerminal(_ shellCmd: String, tag: String) {
        let escapedForAS = shellCmd
            .replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")

        let appleScript = """
        tell application "Terminal"
            activate
            do script "\(escapedForAS)"
        end tell
        """

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        proc.arguments = ["-e", appleScript]
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice

        do {
            try proc.run()
            proc.waitUntilExit()
            if proc.terminationStatus == 0 {
                return
            }
        } catch {
            // Fall through to self-cleaning .command fallback
        }

        let tmpScript = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("clhub-launch-\(tag)-\(Int(Date().timeIntervalSince1970)).command")
        let scriptBody = """
        #!/bin/zsh
        rm -f "$0"
        export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
        \(shellCmd)
        """
        if let _ = try? scriptBody.write(to: tmpScript, atomically: true, encoding: .utf8) {
            try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: tmpScript.path)
            NSWorkspace.shared.open(tmpScript)
        }
    }

    static func launchOllamaApp() -> Bool {
        let appUrl = URL(fileURLWithPath: "/Applications/Ollama.app")
        if FileManager.default.fileExists(atPath: appUrl.path) {
            let cfg = NSWorkspace.OpenConfiguration()
            cfg.activates = false
            NSWorkspace.shared.openApplication(at: appUrl, configuration: cfg)
            return true
        }
        return false
    }

    static func openURL(_ urlString: String) {
        guard let url = URL(string: urlString) else { return }
        NSWorkspace.shared.open(url)
    }
}
