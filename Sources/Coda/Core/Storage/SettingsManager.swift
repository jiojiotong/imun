import SwiftUI

enum AudioQuality: String, CaseIterable, Identifiable {
    case standard
    case higher
    case exhigh
    case lossless
    case hires
    case jyeffect
    case sky
    case jymaster

    var id: String { rawValue }

    /// Highest tier in the unified (cross-platform) menu/badge
    /// vocabulary. Playback's "always highest" preference resolves
    /// to `.jymaster` (see `preferredPlaybackQuality`), but menus
    /// and badges speak unified tiers, where everything above
    /// lossless-plus reads as this one tier -- menu and badge must
    /// agree on it instead of the menu checking `.hires` while the
    /// badge shows an unmapped master tier.
    static let unifiedHighest: AudioQuality = .hires

    /// This tier in unified vocabulary: master/surround tiers fold
    /// into `unifiedHighest`, the rest pass through.
    var unifiedTier: AudioQuality {
        switch self {
        case .jyeffect, .sky, .jymaster: return Self.unifiedHighest
        default: return self
        }
    }

    var displayName: String {
        switch self {
        case .standard: return String(localized: "标准")
        case .higher: return String(localized: "较高")
        case .exhigh: return String(localized: "极高")
        case .lossless: return String(localized: "无损")
        case .hires: return "Hi-Res"
        case .jyeffect: return String(localized: "高清臻音")
        case .sky: return String(localized: "沉浸环绕声")
        case .jymaster: return String(localized: "超清母带")
        }
    }

    var badge: String {
        switch self {
        case .standard: return String(localized: "标准")
        case .higher: return String(localized: "较高")
        case .exhigh: return String(localized: "极高")
        case .lossless: return String(localized: "无损")
        case .hires: return String(localized: "高解析")
        case .jyeffect: return String(localized: "高清臻音")
        case .sky: return String(localized: "沉浸环绕声")
        case .jymaster: return String(localized: "超清母带")
        }
    }
}

enum AppAppearance: String, CaseIterable, Identifiable {
    case auto, light, dark

    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .auto: return String(localized: "跟随系统")
        case .light: return String(localized: "浅色")
        case .dark: return String(localized: "深色")
        }
    }

    var colorScheme: ColorScheme? {
        switch self {
        case .auto: return nil
        case .light: return .light
        case .dark: return .dark
        }
    }
}

/// What to show above Japanese lyrics.
enum LyricsAnnotation: String, CaseIterable, Identifiable {
    case off
    case romaji
    case furigana

    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .off: return String(localized: "关闭")
        case .romaji: return String(localized: "罗马音")
        case .furigana: return String(localized: "汉字读音")
        }
    }
}

/// How the now-playing lyrics are typeset. Classic is the
/// Apple-Music-style column; huiguang （绘光） is the kinetic
/// per-glyph style (staggered sizes, glow and lift on the sung
/// characters). Opt-in only: classic stays the default.
enum LyricsStyle: String, CaseIterable, Identifiable {
    case classic
    case huiguang

    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .classic: return String(localized: "经典")
        case .huiguang: return String(localized: "绘光")
        }
    }
}

@MainActor
final class SettingsManager: ObservableObject {
    static let shared = SettingsManager()

    /// Internal rather than private: `AudioCache` reads its own limit straight
    /// from `UserDefaults` before any settings object exists, and must spell
    /// the key the same way.
    enum Keys {
        static let quality = "settings.audioQuality"
        static let highestQuality = "settings.alwaysHighestAudioQuality"
        static let appearance = "settings.appearance"
        static let showTranslation = "settings.showLyricsTranslation"
        static let showRomaji = "settings.showLyricsRomaji"  // migrated to `annotation`
        static let annotation = "settings.lyricsAnnotation"
        static let lyricsStyle = "settings.lyricsStyle"
        static let verbatimLyrics = "settings.verbatimLyrics"
        /// Volume / FM mode are session state, not settings; older builds
        /// persisted them and nothing reads them back.
        static let legacySessionState = ["settings.volume", "settings.fmMode"]
        /// Gray-track unblocking is always on; these settings were removed.
        static let legacyUnblock = ["settings.enableUnblock", "settings.enabledUnblockSources"]
        static let autoCheckUpdates = "settings.autoCheckUpdates"
        static let desktopLyrics = "settings.showDesktopLyrics"
        #if os(macOS)
        static let automix = "settings.automixEnabled"
        static let automixTransitions = "settings.automixTransitions"
        static let automixOrder = "settings.automixOrder"
        static let loudnessCompensation = "settings.loudnessCompensation"
        static let audioCacheLimit = "settings.audioCacheLimit"
        static let outputDevice = "settings.outputDeviceUID"
        #endif
        static let desktopLyricsCentered = "settings.desktopLyricsCentered"
        static let mainWindowAmbientBackground = "settings.showMainWindowAmbientBackground"
        static let mainWindowAmbientBackgroundIntensity = "settings.mainWindowAmbientBackgroundIntensity"
        static let enableAudioCache = "settings.enableAudioCache"
        static let audioCacheSizeMB = "settings.audioCacheSizeMB"
        static let audioCacheAutomatic = "settings.audioCacheAutomatic"
    }

    @Published var audioQuality: AudioQuality {
        didSet { UserDefaults.standard.set(audioQuality.rawValue, forKey: Keys.quality) }
    }

    @Published var alwaysHighestAudioQuality: Bool {
        didSet { UserDefaults.standard.set(alwaysHighestAudioQuality, forKey: Keys.highestQuality) }
    }

    var preferredPlaybackQuality: AudioQuality {
        alwaysHighestAudioQuality ? .jymaster : audioQuality
    }

    /// Stored settings written by another build (or hand-edited)
    /// may carry the wrong plist type: a string "2000" read with
    /// `as? Int` was nil, so a manual cache size silently became
    /// automatic-plus-default and was written back over the
    /// choice. Accept numbers and their string spellings.
    nonisolated static func storedBool(_ value: Any?) -> Bool? {
        if let string = value as? String {
            switch string.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
            case "true", "yes", "1": return true
            case "false", "no", "0": return false
            default: return nil
            }
        }
        return (value as? NSNumber)?.boolValue
    }

    nonisolated static func storedInt(_ value: Any?) -> Int? {
        if let string = value as? String {
            let string = string.trimmingCharacters(in: .whitespacesAndNewlines)
            if let int = Int(string) { return int }
            // Int(Double) traps past Int.max; a hand-edited
            // "1e20" must read as absent, not crash launch.
            guard let double = Double(string), double.isFinite,
                  abs(double) < 9.0e18 else { return nil }
            return Int(double)
        }
        guard let number = value as? NSNumber,
              abs(number.doubleValue) < 9.0e18 else { return nil }
        return number.intValue
    }

    nonisolated static func storedDouble(_ value: Any?) -> Double? {
        // "nan"/"inf" spellings and non-finite numbers are not a
        // stored preference; read them as absent like other junk.
        if let string = value as? String {
            guard let double = Double(string.trimmingCharacters(in: .whitespacesAndNewlines)),
                  double.isFinite else { return nil }
            return double
        }
        guard let double = (value as? NSNumber)?.doubleValue, double.isFinite else { return nil }
        return double
    }

    nonisolated static let audioCacheSizeRangeMB = 100...10_000
    nonisolated static let audioCacheSizeStepMB = 100

    /// Use locally stored audio files before resolving a remote source and
    /// retain completed remote playback for future requests.
    @Published var enableAudioCache: Bool {
        didSet { UserDefaults.standard.set(enableAudioCache, forKey: Keys.enableAudioCache) }
    }

    /// Size the song cache from the device's free space instead of
    /// `audioCacheSizeMB`; see `AutomaticCacheLimit`.
    @Published var audioCacheAutomatic: Bool {
        didSet { UserDefaults.standard.set(audioCacheAutomatic, forKey: Keys.audioCacheAutomatic) }
    }

    nonisolated static func normalizedAudioCacheSizeMB(_ value: Int) -> Int {
        let boundedValue = min(
            max(value, audioCacheSizeRangeMB.lowerBound),
            audioCacheSizeRangeMB.upperBound
        )
        let distanceFromLowerBound = boundedValue - audioCacheSizeRangeMB.lowerBound
        return audioCacheSizeRangeMB.lowerBound
            + Int((Double(distanceFromLowerBound) / Double(audioCacheSizeStepMB)).rounded())
                * audioCacheSizeStepMB
    }

    @Published var audioCacheSizeMB: Int {
        didSet {
            // Assigning inside didSet does not re-fire it, so the
            // normalized value must be persisted here explicitly --
            // otherwise the UI showed the rounded size while the
            // stored (pre-rounding) size came back on next launch.
            let normalizedValue = Self.normalizedAudioCacheSizeMB(audioCacheSizeMB)
            if normalizedValue != audioCacheSizeMB {
                audioCacheSizeMB = normalizedValue
            }
            UserDefaults.standard.set(normalizedValue, forKey: Keys.audioCacheSizeMB)
        }
    }

    // Retain the legacy sync value, but appearance now always follows the system.
    @Published private(set) var appearance: AppAppearance = .auto


    @Published var showLyricsTranslation: Bool {
        didSet { UserDefaults.standard.set(showLyricsTranslation, forKey: Keys.showTranslation) }
    }

    /// Check for updates on launch. When off, no update sheet appears
    /// automatically; the user can still check manually (#42).
    @Published var autoCheckUpdates: Bool {
        didSet {
            UserDefaults.standard.set(autoCheckUpdates, forKey: Keys.autoCheckUpdates)
            #if os(macOS)
            UpdaterManager.shared.setAutomaticChecks(autoCheckUpdates)
            #endif
        }
    }

    /// Reading shown for Japanese lyrics: a romaji line above, furigana over
    /// the kanji, or nothing.
    @Published var lyricsAnnotation: LyricsAnnotation {
        didSet { UserDefaults.standard.set(lyricsAnnotation.rawValue, forKey: Keys.annotation) }
    }

    /// Now-playing lyric typesetting; see `LyricsStyle`.
    @Published var lyricsStyle: LyricsStyle {
        didSet { UserDefaults.standard.set(lyricsStyle.rawValue, forKey: Keys.lyricsStyle) }
    }

    /// Karaoke-style word-by-word highlighting when the song has verbatim
    /// (yrc) lyrics; falls back to line highlighting when it doesn't.
    @Published private(set) var verbatimLyrics = true

    /// Floating desktop lyrics window (LyricsX-style).
    @Published var showDesktopLyrics: Bool {
        didSet { UserDefaults.standard.set(showDesktopLyrics, forKey: Keys.desktopLyrics) }
    }
    #if os(macOS)

    /// The AutoMix master switch. Off means no per-track analysis at all, and
    /// every sub-setting below is inert. Opt-in: AutoMix costs CPU (analysis),
    /// sometimes network (the order's candidates),
    /// so it does not turn itself on. macOS-only for now (spec §7).
    @Published var automixEnabled: Bool {
        didSet { UserDefaults.standard.set(automixEnabled, forKey: Keys.automix) }
    }

    /// Beat-matched / crossfaded hand-overs between queue tracks. Off still
    /// gives gapless playback, and off is *only* a statement about the seam:
    /// analysis still runs when another sub-setting below wants it.
    @Published var automixTransitionsEnabled: Bool {
        didSet {
            UserDefaults.standard.set(automixTransitionsEnabled,
                                      forKey: Keys.automixTransitions)
        }
    }

    /// The `.autoMix` queue order — reorder the queue by how well the seams
    /// come out. It scores candidates, which means downloading tracks the
    /// listener has not asked for yet, so it is off by default even under an
    /// AutoMix that is on.
    @Published var automixOrderEnabled: Bool {
        didSet { UserDefaults.standard.set(automixOrderEnabled, forKey: Keys.automixOrder) }
    }

    /// Even out mastering loudness differences between songs, so the next
    /// track does not arrive several dB louder. Needs AutoMix's per-track
    /// analysis, so it is inert while AutoMix is off.
    @Published var loudnessCompensationEnabled: Bool {
        didSet {
            UserDefaults.standard.set(loudnessCompensationEnabled,
                                      forKey: Keys.loudnessCompensation)
        }
    }

    /// Audio cache LRU limit in bytes; 0 = unlimited. AudioCache reads the
    /// same defaults key at startup and receives changes from here.
    @Published var audioCacheLimit: Int64 {
        didSet {
            // 0 means unlimited; a negative stored value (older build,
            // hand-edited defaults) read as "unlimited" in the engine
            // but rendered as a negative size in the picker.
            let normalizedValue = max(0, audioCacheLimit)
            if normalizedValue != audioCacheLimit {
                audioCacheLimit = normalizedValue
            }
            UserDefaults.standard.set(normalizedValue, forKey: Keys.audioCacheLimit)
            Task { await EngineAudioCache.shared.setLimitBytes(normalizedValue) }
        }
    }

    /// CoreAudio UID of the chosen output device; "" follows the system
    /// default. UID rather than the numeric AudioDeviceID, which is not
    /// stable across launches. Written by `AudioOutputController`.
    @Published var outputDeviceUID: String {
        didSet { UserDefaults.standard.set(outputDeviceUID, forKey: Keys.outputDevice) }
    }
    #endif

    /// Lock the desktop-lyrics capsule to the horizontal centre of the screen
    /// instead of the free-drag position (#48).
    @Published var desktopLyricsCentered: Bool {
        didSet { UserDefaults.standard.set(desktopLyricsCentered, forKey: Keys.desktopLyricsCentered) }
    }

    nonisolated static let mainWindowAmbientBackgroundIntensityRange = 0.5...1.5

    #if os(macOS)
    /// Default song-cache ceiling, shared with `AudioCache` so the two cannot
    /// disagree about what "unset" means.
    nonisolated static let defaultAudioCacheLimit: Int64 = 2_147_483_648  // 2 GB
    #endif

    /// Retained for compatibility with existing views and older sync records.
    @Published private(set) var showMainWindowAmbientBackground = false

    nonisolated static func normalizedAmbientBackgroundIntensity(_ value: Double) -> Double {
        // NaN survives min/max clamping and would poison every tint
        // computation downstream; non-finite means "unset".
        guard value.isFinite else { return 1 }
        return min(max(value, mainWindowAmbientBackgroundIntensityRange.lowerBound),
                   mainWindowAmbientBackgroundIntensityRange.upperBound)
    }

    /// Multiplier applied to the main interface's artwork tint.
    @Published var mainWindowAmbientBackgroundIntensity: Double {
        didSet {
            let normalizedValue = Self.normalizedAmbientBackgroundIntensity(
                mainWindowAmbientBackgroundIntensity)
            if normalizedValue != mainWindowAmbientBackgroundIntensity {
                mainWindowAmbientBackgroundIntensity = normalizedValue
            }
            UserDefaults.standard.set(
                normalizedValue,
                forKey: Keys.mainWindowAmbientBackgroundIntensity
            )
        }
    }
    private init() {
        let defaults = UserDefaults.standard
        audioQuality = defaults.string(forKey: Keys.quality).flatMap(AudioQuality.init) ?? .exhigh
        alwaysHighestAudioQuality = Self.storedBool(defaults.object(forKey: Keys.highestQuality)) ?? false
        enableAudioCache = Self.storedBool(defaults.object(forKey: Keys.enableAudioCache)) ?? true
        // A size somebody chose stays chosen. An absent setting, the current
        // default, and the old released default (500 MB) all mean the user has
        // not opted out of the bounded automatic playback cache. The explicit
        // mode key wins so a deliberate legacy 500 MB choice is preserved.
        let storedAudioCacheSizeMB = Self.storedInt(defaults.object(forKey: Keys.audioCacheSizeMB))
        let storedAutomatic = Self.storedBool(defaults.object(forKey: Keys.audioCacheAutomatic))
        let inferredAutomatic = storedAutomatic ?? {
            guard let storedAudioCacheSizeMB else { return true }
            return storedAudioCacheSizeMB == AudioCache.defaultMaximumSizeMB
                || storedAudioCacheSizeMB == AudioCache.legacyDefaultMaximumSizeMB
        }()
        audioCacheAutomatic = inferredAutomatic
        let sizeToStore = storedAudioCacheSizeMB ?? AudioCache.defaultMaximumSizeMB
        let normalizedAudioCacheSizeMB = Self.normalizedAudioCacheSizeMB(sizeToStore)
        audioCacheSizeMB = normalizedAudioCacheSizeMB
        defaults.set(normalizedAudioCacheSizeMB, forKey: Keys.audioCacheSizeMB)
        defaults.set(inferredAutomatic, forKey: Keys.audioCacheAutomatic)
        defaults.set(AppAppearance.auto.rawValue, forKey: Keys.appearance)
        defaults.removeObject(forKey: "settings.nowPlayingMode")
        showLyricsTranslation = Self.storedBool(defaults.object(forKey: Keys.showTranslation)) ?? true
        // Carry over the old on/off romaji toggle for anyone who had it on.
        let storedAnnotationRaw = defaults.string(forKey: Keys.annotation)
        let knownAnnotation = storedAnnotationRaw.flatMap(LyricsAnnotation.init)
        let storedAnnotation = knownAnnotation
            ?? ((Self.storedBool(defaults.object(forKey: Keys.showRomaji)) ?? false) ? .romaji : .off)
        // Furigana no longer has a settings entry; keep only the romaji toggle.
        let annotation = storedAnnotation == .furigana ? LyricsAnnotation.off : storedAnnotation
        lyricsAnnotation = annotation
        // An annotation this build does not know (written by a
        // newer build) stays stored for that build, like the
        // unknown audio quality above; only known/absent values
        // are rewritten with the folded/migrated spelling.
        if knownAnnotation != nil || storedAnnotationRaw == nil {
            defaults.set(annotation.rawValue, forKey: Keys.annotation)
        }
        // Default classic; a style this build does not know stays
        // stored for the build that wrote it, like the annotation.
        let storedStyleRaw = defaults.string(forKey: Keys.lyricsStyle)
        let knownStyle = storedStyleRaw.flatMap(LyricsStyle.init)
        let style = knownStyle ?? .classic
        lyricsStyle = style
        if knownStyle != nil || storedStyleRaw == nil {
            defaults.set(style.rawValue, forKey: Keys.lyricsStyle)
        }
        defaults.set(true, forKey: Keys.verbatimLyrics)
        Keys.legacyUnblock.forEach(defaults.removeObject(forKey:))
        Keys.legacySessionState.forEach(defaults.removeObject(forKey:))
        autoCheckUpdates = Self.storedBool(defaults.object(forKey: Keys.autoCheckUpdates)) ?? true
        showDesktopLyrics = Self.storedBool(defaults.object(forKey: Keys.desktopLyrics)) ?? false
        #if os(macOS)
        automixEnabled = Self.storedBool(defaults.object(forKey: Keys.automix)) ?? false
        automixTransitionsEnabled =
            Self.storedBool(defaults.object(forKey: Keys.automixTransitions)) ?? true
        automixOrderEnabled = Self.storedBool(defaults.object(forKey: Keys.automixOrder)) ?? false
        loudnessCompensationEnabled =
            Self.storedBool(defaults.object(forKey: Keys.loudnessCompensation)) ?? true
        // Read the same way EngineAudioCache does (integer(forKey:)):
        // a non-numeric stored value used to read as the 2 GB default
        // here but as 0 = unlimited in the engine. Write the
        // normalized value back so both sides agree from now on.
        let cacheLimit = defaults.object(forKey: Keys.audioCacheLimit) != nil
            ? max(0, Int64(defaults.integer(forKey: Keys.audioCacheLimit)))
            : Self.defaultAudioCacheLimit
        audioCacheLimit = cacheLimit
        defaults.set(cacheLimit, forKey: Keys.audioCacheLimit)
        outputDeviceUID = defaults.string(forKey: Keys.outputDevice) ?? ""
        #endif
        desktopLyricsCentered = Self.storedBool(defaults.object(forKey: Keys.desktopLyricsCentered)) ?? false
        defaults.set(false, forKey: Keys.mainWindowAmbientBackground)
        let storedAmbientBackgroundIntensity = Self.storedDouble(defaults.object(
            forKey: Keys.mainWindowAmbientBackgroundIntensity
        )) ?? 1
        mainWindowAmbientBackgroundIntensity =
            Self.normalizedAmbientBackgroundIntensity(storedAmbientBackgroundIntensity)
        // Write the normalized value back like the cache size above,
        // so a hand-edited out-of-range/non-numeric stored value does
        // not disagree with the in-memory setting on every launch.
        defaults.set(mainWindowAmbientBackgroundIntensity,
                     forKey: Keys.mainWindowAmbientBackgroundIntensity)
    }
}
