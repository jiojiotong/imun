#if os(macOS)
import SwiftUI
import AppKit
import OSLog

public struct UserShortcut: Codable, Equatable {
    static let unassigned = UserShortcut(key: "", modifiers: [])
    public var key: String
    public var modifiers: ShortcutModifiers

    public struct ShortcutModifiers: OptionSet, Codable, Equatable {
        public let rawValue: Int
        public init(rawValue: Int) { self.rawValue = rawValue }

        public static let command = ShortcutModifiers(rawValue: 1 << 0)
        public static let shift   = ShortcutModifiers(rawValue: 1 << 1)
        public static let option  = ShortcutModifiers(rawValue: 1 << 2)
        public static let control = ShortcutModifiers(rawValue: 1 << 3)

        public var eventModifiers: EventModifiers {
            var flags: EventModifiers = []
            if contains(.command) { flags.insert(.command) }
            if contains(.shift) { flags.insert(.shift) }
            if contains(.option) { flags.insert(.option) }
            if contains(.control) { flags.insert(.control) }
            return flags
        }

        public init(nsFlags: NSEvent.ModifierFlags) {
            var flags: ShortcutModifiers = []
            if nsFlags.contains(.command) { flags.insert(.command) }
            if nsFlags.contains(.shift) { flags.insert(.shift) }
            if nsFlags.contains(.option) { flags.insert(.option) }
            if nsFlags.contains(.control) { flags.insert(.control) }
            self = flags
        }
    }

    /// Only the four known modifier bits; a stored rawValue with
    /// unknown bits never equalled a live event's modifiers, so the
    /// shortcut displayed fine but could never fire.
    var normalized: UserShortcut {
        UserShortcut(key: key, modifiers: modifiers.intersection(
            [.command, .shift, .option, .control]))
    }

    /// Comparison form: ⇧S records as "S" (charactersIgnoringModifiers
    /// keeps Shift) while the default spells it "s", so letter keys
    /// compare case-insensitively.
    var matchKey: String { Self.canonicalMatchKey(key) }

    /// ⇧1 records as "!" while a stored/default spelling may be
    /// "1" with Shift: both are the same physical combination, so
    /// duplicate checks and event matching canonicalize shifted
    /// symbols to their unshifted twin (modifiers still compared
    /// separately, so "!" unshifted never matches plain "1").
    static func canonicalMatchKey(_ key: String) -> String {
        if key.count == 1, key.first?.isLetter == true { return key.lowercased() }
        let unshifted: [String: String] = [
            "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6",
            "&": "7", "*": "8", "(": "9", ")": "0", "_": "-", "+": "=",
            "{": "[", "}": "]", "|": "\\", ":": ";", "\"": "'",
            "<": ",", ">": ".", "?": "/", "~": "`",
        ]
        return unshifted[key] ?? key
    }

    public var keyboardShortcut: KeyboardShortcut? {
        // Character(String) traps on multi-grapheme strings; a
        // corrupt or hand-edited stored key must not crash the menu.
        guard key.count == 1, let character = key.first else { return nil }
        return KeyboardShortcut(KeyEquivalent(character), modifiers: modifiers.eventModifiers)
    }

    public var displayString: String {
        if key.isEmpty { return String(localized: "无") }
        var str = ""
        if modifiers.contains(.control) { str += "⌃" }
        if modifiers.contains(.option) { str += "⌥" }
        if modifiers.contains(.shift) { str += "⇧" }
        if modifiers.contains(.command) { str += "⌘" }
        
        switch key {
        case " ": str += "Space"
        case "\u{F703}": str += "→"
        case "\u{F702}": str += "←"
        case "\u{F700}": str += "↑"
        case "\u{F701}": str += "↓"
        case "\u{1B}": str += "⎋"
        case "\u{F704}": str += "F1"
        case "\u{F705}": str += "F2"
        case "\u{F706}": str += "F3"
        case "\u{F707}": str += "F4"
        case "\u{F708}": str += "F5"
        case "\u{F709}": str += "F6"
        case "\u{F70A}": str += "F7"
        case "\u{F70B}": str += "F8"
        case "\u{F70C}": str += "F9"
        case "\u{F70D}": str += "F10"
        case "\u{F70E}": str += "F11"
        case "\u{F70F}": str += "F12"
        case "\r": str += "↩"
        case "\u{7F}": str += "⌫"
        default: str += key.uppercased()
        }
        return str
    }
}

public enum ShortcutAction: String, Codable, CaseIterable, Identifiable, Hashable {
    case togglePlayPause
    case nextTrack
    case previousTrack
    case cycleQueueOrder
    case cycleRepeatMode
    case toggleLike
    case toggleLyrics
    case toggleQueue
    case closeImmersive
    case volumeUp
    case volumeDown

    public var id: String { rawValue }

    public var displayName: String {
        switch self {
        case .togglePlayPause: return String(localized: "播放 / 暂停")
        case .nextTrack: return String(localized: "下一首")
        case .previousTrack: return String(localized: "上一首")
        case .cycleQueueOrder: return String(localized: "播放顺序")
        case .cycleRepeatMode: return String(localized: "循环模式")
        case .toggleLike: return String(localized: "喜欢")
        case .toggleLyrics: return String(localized: "歌词")
        case .toggleQueue: return String(localized: "播放队列")
        case .closeImmersive: return String(localized: "关闭播放页")
        case .volumeUp: return String(localized: "增加音量")
        case .volumeDown: return String(localized: "减少音量")
        }
    }

    public var defaultShortcut: UserShortcut {
        switch self {
        case .togglePlayPause: return UserShortcut(key: " ", modifiers: [])
        case .nextTrack: return UserShortcut(key: "\u{F703}", modifiers: [.command])
        case .previousTrack: return UserShortcut(key: "\u{F702}", modifiers: [.command])
        case .cycleQueueOrder: return UserShortcut(key: "s", modifiers: [.command, .shift])
        case .cycleRepeatMode: return UserShortcut(key: "r", modifiers: [.command, .shift])
        case .toggleLike: return UserShortcut(key: "l", modifiers: [.command, .shift])
        case .toggleLyrics: return UserShortcut(key: "l", modifiers: [.command])
        case .toggleQueue: return UserShortcut(key: "u", modifiers: [.command])
        case .closeImmersive: return UserShortcut(key: "", modifiers: [])
        case .volumeUp: return UserShortcut(key: "\u{F700}", modifiers: [.command])
        case .volumeDown: return UserShortcut(key: "\u{F701}", modifiers: [.command])
        }
    }
}

// MARK: - Global shortcut registration

@MainActor
protocol GlobalShortcutRegistry {
    func registerForAction(_ action: ShortcutAction, shortcut: UserShortcut) -> GlobalHotKeyRegistrationResult
    func unregister(action: ShortcutAction)
}

extension GlobalHotKeyManager: GlobalShortcutRegistry {}

private struct ShortcutBindings: Codable, Equatable {
    var app: [ShortcutAction: UserShortcut]
    var global: [ShortcutAction: UserShortcut]

    static var defaults: Self {
        // Global hotkeys are opt-in; resetting must not claim system-wide key combinations.
        Self(app: Dictionary(uniqueKeysWithValues: ShortcutAction.allCases.map { ($0, $0.defaultShortcut) }), global: [:])
    }

    private enum CodingKeys: String, CodingKey { case app, global }

    init(app: [ShortcutAction: UserShortcut], global: [ShortcutAction: UserShortcut]) {
        self.app = app
        self.global = global
    }

    /// Tolerant decode: an action this build does not know (written
    /// by a newer build) used to fail the whole decode and reset
    /// every shortcut; a missing action (added in a newer build)
    /// showed its default in Settings/menu but the local monitor
    /// iterated only stored entries, so it never fired.
    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        func decodeScope(_ key: CodingKeys) throws -> [ShortcutAction: UserShortcut] {
            var result: [ShortcutAction: UserShortcut] = [:]
            func keep(_ name: String, _ shortcut: UserShortcut) {
                if let action = ShortcutAction(rawValue: name) {
                    result[action] = shortcut.normalized
                }
            }
            // The shipped format is Dictionary's alternating
            // key/value array (enum keys are not JSON object keys);
            // also accept a keyed object so either spelling loads.
            if let raw = try? container.decode([String: UserShortcut].self, forKey: key) {
                for (name, shortcut) in raw { keep(name, shortcut) }
                return result
            }
            guard container.contains(key) else { return result }
            var unkeyed = try container.nestedUnkeyedContainer(forKey: key)
            while !unkeyed.isAtEnd {
                let name = try unkeyed.decode(String.self)
                let shortcut = try unkeyed.decode(UserShortcut.self)
                keep(name, shortcut)
            }
            return result
        }
        app = try decodeScope(.app)
        global = try decodeScope(.global)
        for action in ShortcutAction.allCases where app[action] == nil {
            app[action] = action.defaultShortcut
        }
    }

    func encode(to encoder: Encoder) throws {
        // Keep the shipped alternating-array spelling so a downgrade
        // still reads these bindings.
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(app, forKey: .app)
        try container.encode(global, forKey: .global)
    }
}

enum ShortcutSettingsError: LocalizedError, Equatable {
    case invalidShortcut, registrationFailed, reservedShortcut
    case duplicateShortcut(String)

    var errorDescription: String? {
        switch self {
        case .invalidShortcut: String(localized: "此组合无法用作全局快捷键")
        case .registrationFailed: String(localized: "快捷键不可用，原设置已保留")
        case .reservedShortcut: String(localized: "此组合为系统保留快捷键，无法使用")
        case .duplicateShortcut(let action):
            String(localized: "此组合已用于「\(action)」，请先清除那边的设置")
        }
    }
}

@MainActor
final class ShortcutManager: ObservableObject {
    static let shared = ShortcutManager(userDefaults: .standard, hotKeys: GlobalHotKeyManager.shared)
    
    @Published private var bindings = ShortcutBindings.defaults
    var appShortcuts: [ShortcutAction: UserShortcut] { bindings.app }
    var globalShortcuts: [ShortcutAction: UserShortcut] { bindings.global }
    
    private let userDefaults: UserDefaults
    private let hotKeys: any GlobalShortcutRegistry
    private let logger = Logger(subsystem: "Coda", category: "Shortcuts")
    static let bindingsKey = "settings.shortcuts"
    private let appPrefix = "settings.shortcut."
    private let globalPrefix = "settings.globalShortcut."
    
    init(userDefaults: UserDefaults, hotKeys: any GlobalShortcutRegistry) {
        self.userDefaults = userDefaults
        self.hotKeys = hotKeys
        loadShortcuts()
    }
    
    private func loadShortcuts() {
        do {
            if let data = userDefaults.data(forKey: Self.bindingsKey) {
                bindings = try JSONDecoder().decode(ShortcutBindings.self, from: data)
            } else {
                var migrated = ShortcutBindings.defaults
                for action in ShortcutAction.allCases {
                    if let data = userDefaults.data(forKey: appPrefix + action.rawValue) {
                        migrated.app[action] = try JSONDecoder().decode(UserShortcut.self, from: data).normalized
                    }
                    if let data = userDefaults.data(forKey: globalPrefix + action.rawValue) {
                        migrated.global[action] = try JSONDecoder().decode(UserShortcut.self, from: data).normalized
                    }
                }
                let data = try JSONEncoder().encode(migrated)
                userDefaults.set(data, forKey: Self.bindingsKey)
                bindings = migrated
                for action in ShortcutAction.allCases {
                    userDefaults.removeObject(forKey: appPrefix + action.rawValue)
                    userDefaults.removeObject(forKey: globalPrefix + action.rawValue)
                }
            }
        } catch {
            // Retain unreadable stored data; defaults keep the app usable until the user replaces it.
            logger.error("Cannot load shortcuts: \(error.localizedDescription)")
            ToastCenter.shared.show(String(localized: "无法读取快捷键，暂用默认设置"))
        }
        for (action, shortcut) in globalShortcuts where !shortcut.key.isEmpty {
            // A dangerous combination stored by an older build
            // (unmodified Space, ⌘Q) must not re-arm itself at
            // launch just because it predates the guard.
            guard Self.canRegisterGlobally(shortcut) else {
                logger.error("Refusing stored global shortcut for \(action.rawValue)")
                ToastCenter.shared.show(String(localized: "全局快捷键未能启用"))
                continue
            }
            switch hotKeys.registerForAction(action, shortcut: shortcut) {
            case .registered: break
            case .invalidShortcut, .registrationFailed:
                logger.error("Cannot restore global shortcut for \(action.rawValue)")
                ToastCenter.shared.show(String(localized: "全局快捷键未能启用"))
            }
        }
    }
    
    /// Combinations macOS itself owns. Recording ⌘Q as an app
    /// shortcut made the local monitor swallow it before the menu,
    /// so the app could no longer be quit from the keyboard;
    /// globally it would steal quit from every app.
    static func isReservedCombination(_ shortcut: UserShortcut) -> Bool {
        let key = shortcut.matchKey
        let modifiers = shortcut.normalized.modifiers
        if modifiers == [.command] {
            return ["q", "w", "h", "m", ",", " ", "\t"].contains(key)
        }
        // Log out (⌘⇧Q, ⌘⌥⇧Q) and Force Quit (⌘⌥⎋).
        if key == "q", modifiers.contains(.command), modifiers.contains(.shift) {
            return true
        }
        return key == "\u{1B}" && modifiers == [.command, .option]
    }

    /// A global hotkey with no modifier claims that key in every
    /// app: recording Space globally made typing impossible.
    /// Function and arrow keys are the exception -- they type
    /// nothing. (App-scope unmodified keys stay allowed; the
    /// monitor already yields while editing text.)
    static func canRegisterGlobally(_ shortcut: UserShortcut) -> Bool {
        guard !shortcut.key.isEmpty else { return true }
        if isReservedCombination(shortcut) { return false }
        guard shortcut.normalized.modifiers.isEmpty else { return true }
        let functionOrArrow: Set<String> = [
            "\u{F700}", "\u{F701}", "\u{F702}", "\u{F703}",
            "\u{F704}", "\u{F705}", "\u{F706}", "\u{F707}",
            "\u{F708}", "\u{F709}", "\u{F70A}", "\u{F70B}",
            "\u{F70C}", "\u{F70D}", "\u{F70E}", "\u{F70F}",
        ]
        return functionOrArrow.contains(shortcut.key)
    }

    /// 设置快捷键，采用"先注册新快捷键，成功后再替换旧快捷键"策略。
    /// 若系统注册失败，UserDefaults 不会被修改，原有快捷键保持不变。
    func setShortcut(_ rawShortcut: UserShortcut, for action: ShortcutAction, isGlobal: Bool) throws {
        let shortcut = rawShortcut.normalized
        // A multi-grapheme key (dead-key composition, hand-edited
        // store) displayed as a shortcut but could never match an
        // event in-app, while the global registrar silently used
        // its first character. Reject it at recording time.
        guard shortcut.key.count <= 1 else { throw ShortcutSettingsError.invalidShortcut }
        guard shortcut != self.shortcut(for: action, isGlobal: isGlobal) else { return }
        if !shortcut.key.isEmpty, Self.isReservedCombination(shortcut) {
            throw ShortcutSettingsError.reservedShortcut
        }
        if isGlobal, !Self.canRegisterGlobally(shortcut) {
            throw ShortcutSettingsError.invalidShortcut
        }
        // The same combination on two actions in one scope fired
        // whichever the dictionary happened to iterate first --
        // effectively a random action per launch.
        if !shortcut.key.isEmpty {
            let scope = isGlobal ? bindings.global : bindings.app
            for (other, existing) in scope where other != action {
                if existing.matchKey == shortcut.matchKey,
                   existing.normalized.modifiers == shortcut.modifiers {
                    throw ShortcutSettingsError.duplicateShortcut(other.displayName)
                }
            }
        }
        var updated = bindings
        if isGlobal { updated.global[action] = shortcut }
        else { updated.app[action] = shortcut }
        let data = try JSONEncoder().encode(updated)

        if isGlobal {
            if shortcut.key.isEmpty {
                hotKeys.unregister(action: action)
            } else {
                switch hotKeys.registerForAction(action, shortcut: shortcut) {
                case .registered: break
                case .invalidShortcut: throw ShortcutSettingsError.invalidShortcut
                case .registrationFailed: throw ShortcutSettingsError.registrationFailed
                }
            }
        }
        userDefaults.set(data, forKey: Self.bindingsKey)
        bindings = updated
    }

    func clearShortcut(for action: ShortcutAction, isGlobal: Bool) throws {
        try setShortcut(.unassigned, for: action, isGlobal: isGlobal)
    }

    func resetToDefaults() throws {
        let defaults = ShortcutBindings.defaults
        let data = try JSONEncoder().encode(defaults)
        for (action, shortcut) in globalShortcuts where !shortcut.key.isEmpty {
            hotKeys.unregister(action: action)
        }
        userDefaults.set(data, forKey: Self.bindingsKey)
        if bindings != defaults { bindings = defaults }
    }
    
    func shortcut(for action: ShortcutAction, isGlobal: Bool) -> UserShortcut {
        if isGlobal {
            return globalShortcuts[action] ?? .unassigned
        } else {
            return appShortcuts[action] ?? action.defaultShortcut
        }
    }
    
    // MARK: - App-internal Key Event Matching (local monitor only)
    // Global hotkeys are handled by GlobalHotKeyManager via Carbon Event Hot Key API.
    
    func handleKeyEvent(_ event: NSEvent) -> Bool {
        let currentModifiers = UserShortcut.ShortcutModifiers(nsFlags: event.modifierFlags)
        
        // We handle some keys only if not editing text
        let editingText = NSApp.keyWindow?.firstResponder is NSText
            || NSApp.keyWindow?.firstResponder is NSTextView
        
        // Match against registered app shortcuts only, in a stable
        // order (dictionary iteration order varies per launch).
        let eventKey = event.charactersIgnoringModifiers ?? ""
        let eventMatchKey = UserShortcut.canonicalMatchKey(eventKey)
        for action in ShortcutAction.allCases {
            // A reserved combination stored by an older build
            // must not keep swallowing ⌘Q in the monitor either.
            guard let shortcut = appShortcuts[action], !shortcut.key.isEmpty,
                  !Self.isReservedCombination(shortcut) else { continue }
            if editingText {
                if shortcut.modifiers.isEmpty || (!shortcut.modifiers.contains(.command) && !shortcut.modifiers.contains(.control)) {
                    continue
                }
            }

            if eventMatchKey == shortcut.matchKey
                && currentModifiers == shortcut.normalized.modifiers {
                executeAction(action)
                return true
            }
        }
        
        return false
    }
    
    func executeAction(_ action: ShortcutAction) {
        Task { @MainActor in
            let player = PlayerService.shared
            switch action {
            case .togglePlayPause:
                player.togglePlayPause()
            case .nextTrack:
                player.next()
            case .previousTrack:
                player.previous()
            case .cycleQueueOrder:
                player.cycleQueueOrder()
            case .cycleRepeatMode:
                player.cycleRepeatMode()
            case .toggleLike:
                if let track = player.currentTrack {
                    await AccountStore.shared.toggleLike(trackID: track.id)
                }
            case .toggleLyrics:
                player.activePanel = player.activePanel == .lyrics ? nil : .lyrics
            case .toggleQueue:
                player.activePanel = player.activePanel == .queue ? nil : .queue
            case .closeImmersive:
                if player.showNowPlaying {
                    player.showNowPlaying = false
                }
            case .volumeUp:
                player.volume = min(player.volume + 0.1, 1.0)
            case .volumeDown:
                player.volume = max(player.volume - 0.1, 0.0)
            }
        }
    }
}
#endif
