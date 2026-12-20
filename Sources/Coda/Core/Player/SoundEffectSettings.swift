import Combine
import Foundation

/// Reverb character for a sound effect. Foundation-only so presets stay
/// portable and testable; the audio player maps it to AVAudioUnitReverb.
enum SoundEffectReverb: String, CaseIterable, Sendable {
    case none
    case smallRoom
    case mediumRoom
    case largeRoom
    case mediumHall
    case largeHall
    case largeHall2
    case cathedral
    case plate
}

/// DSP values for one sound effect: an optional tone curve (applied through a
/// second ten-band EQ after the user's equalizer), a delay/echo tail and a
/// reverb tail.
struct SoundEffectProfile: Equatable, Sendable {
    var reverb: SoundEffectReverb
    var reverbWetDryMix: Float
    var delayTime: Float
    var delayFeedback: Float
    var delayWetDryMix: Float
    var toneGains: [Float]
    var tonePreamp: Float
    /// Slow left-right autopan depth for headphone-oriented 8D effects.
    var panDepth: Float
    var panRateHz: Float
}

enum SoundEffectCategory: String, CaseIterable, Identifiable, Sendable {
    case original
    case device
    case brand
    case spatial
    case everyday

    var id: String { rawValue }

    var title: String {
        switch self {
        case .original: return "基础"
        case .device: return "耳机适配"
        case .brand: return "品牌调音"
        case .spatial: return "空间音频"
        case .everyday: return "实用音效"
        }
    }
}

/// Sound effect preset. Brand names describe an inspired-by tonal signature,
/// not an official partnership or licensed DSP.
struct SoundEffectPreset: Identifiable, Equatable, Sendable {
    let id: String
    let name: String
    let subtitle: String
    let icon: String
    let profile: SoundEffectProfile

    static let offID = "off"

    var category: SoundEffectCategory {
        switch id {
        case Self.offID:
            return .original
        case "airpods4":
            return .device
        case "burmester", "bowersWilkins", "markLevinson", "bangOlufsen",
             "harmanKardon", "bose", "meridian", "dynaudio":
            return .brand
        case "surround", "8d", "spatialAudio", "dolbyAtmos", "qqPanorama", "whaleCloud":
            return .spatial
        default:
            return .everyday
        }
    }

    static let off = SoundEffectPreset(
        id: "off", name: "原声", subtitle: "关闭音效，保持原汁原味",
        icon: "speaker.slash", profile: profile())

    static let airpods4 = SoundEffectPreset(
        id: "airpods4", name: "AirPods 4 降噪",
        subtitle: "开放式佩戴的低频补偿与柔和高频",
        icon: "airpods",
        profile: profile(tone: [1, 1, 1, 0, 0, 0, 0, -1, -1, 0]))

    // MARK: - Brand signatures

    /// Warm, full-bodied, silky-highs presentation with a wide but tidy hall
    /// tail: the "Burmester-style" signature many listeners expect from
    /// premium car audio.
    static let burmester = SoundEffectPreset(
        id: "burmester", name: "柏林之声",
        subtitle: "温暖饱满、通透细腻的豪华空间感",
        icon: "crown.fill",
        profile: profile(reverb: .largeHall2, reverbWet: 24,
                         delayTime: 0.02, feedback: 0, delayWet: 9,
                         tone: [4, 4, 3, 1, 0, 0, 1, 2, 3, 3], preamp: -3))

    static let bowersWilkins = SoundEffectPreset(
        id: "bowersWilkins", name: "宝华韦健",
        subtitle: "通透自然，空气感与细节兼备",
        icon: "hifispeaker.fill",
        profile: profile(reverb: .plate, reverbWet: 12,
                         delayTime: 0.018, feedback: 0, delayWet: 5,
                         tone: [2, 2, 1, 0, 0, 0, 1, 2, 3, 3], preamp: -2))

    static let markLevinson = SoundEffectPreset(
        id: "markLevinson", name: "马克莱文森",
        subtitle: "中性精准，动态从容、声场开阔",
        icon: "waveform.path",
        profile: profile(reverb: .largeHall, reverbWet: 12,
                         delayTime: 0.032, feedback: 4, delayWet: 4,
                         tone: [2, 2, 2, 1, 0, 0, 1, 2, 2, 2], preamp: -2))

    static let bangOlufsen = SoundEffectPreset(
        id: "bangOlufsen", name: "B&O",
        subtitle: "清透空灵，北欧式明亮开阔",
        icon: "circle.hexagongrid",
        profile: profile(reverb: .largeHall, reverbWet: 15,
                         delayTime: 0.024, feedback: 0, delayWet: 6,
                         tone: [2, 2, 1, 0, 1, 2, 2, 3, 3, 3], preamp: -3))

    static let harmanKardon = SoundEffectPreset(
        id: "harmanKardon", name: "哈曼卡顿",
        subtitle: "低频有力，节奏鲜明、明亮有活力",
        icon: "speaker.wave.2.fill",
        profile: profile(reverb: .mediumHall, reverbWet: 11,
                         delayTime: 0.022, feedback: 0, delayWet: 5,
                         tone: [4, 4, 3, 1, 0, 0, 1, 2, 3, 2], preamp: -3))

    static let bose = SoundEffectPreset(
        id: "bose", name: "Bose",
        subtitle: "温暖耐听，饱满中低频与包围感",
        icon: "waveform",
        profile: profile(reverb: .mediumHall, reverbWet: 13,
                         delayTime: 0.03, feedback: 3, delayWet: 5,
                         tone: [4, 3, 2, 1, 1, 0, 0, 0, 1, 1], preamp: -2))

    static let meridian = SoundEffectPreset(
        id: "meridian", name: "英国之宝",
        subtitle: "顺滑流畅，中频自然、柔和细腻",
        icon: "globe",
        profile: profile(reverb: .largeHall, reverbWet: 13,
                         delayTime: 0.026, feedback: 0, delayWet: 5,
                         tone: [2, 2, 1, 1, 0, 1, 1, 2, 2, 2], preamp: -2))

    static let dynaudio = SoundEffectPreset(
        id: "dynaudio", name: "丹拿",
        subtitle: "干净克制，均衡准确的原音风格",
        icon: "music.note",
        profile: profile(reverb: .mediumHall, reverbWet: 9,
                         delayTime: 0.018, feedback: 0, delayWet: 4,
                         tone: [1, 1, 1, 0, 0, 0, 1, 1, 2, 2], preamp: -1))

    // MARK: - Spatial audio

    static let surround = SoundEffectPreset(
        id: "surround", name: "3D环绕",
        subtitle: "宽阔空间感与轻微环绕延时",
        icon: "dot.radiowaves.left.and.right",
        profile: profile(reverb: .largeHall, reverbWet: 18,
                         delayTime: 0.02, feedback: 0, delayWet: 8,
                         tone: [0, 0, 0, 0, 0, 0, 1, 1, 1, 1], preamp: -1))

    static let eightD = SoundEffectPreset(
        id: "8d", name: "8D环绕",
        subtitle: "耳机双声道自动左右移动",
        icon: "headphones",
        profile: profile(reverb: .largeHall2, reverbWet: 14,
                         delayTime: 0.018, feedback: 0, delayWet: 5,
                         tone: [0, 0, 0, 0, 0, 0, 1, 1, 1, 1], preamp: -1,
                         panDepth: 0.82, panRateHz: 0.055))

    static let spatialAudio = SoundEffectPreset(
        id: "spatialAudio", name: "空间音频风格",
        subtitle: "双声道空间感模拟，不含头部追踪",
        icon: "headphones",
        profile: profile(reverb: .largeHall2, reverbWet: 22,
                         delayTime: 0.026, feedback: 0, delayWet: 8,
                         tone: [0, 0, 0, 0, 0, 0, 0, 1, 1, 1], preamp: -2))

    static let dolbyAtmos = SoundEffectPreset(
        id: "dolbyAtmos", name: "杜比全景声",
        subtitle: "全景环绕，宽广而沉浸的听感",
        icon: "rectangle.stack.fill",
        profile: profile(reverb: .largeHall, reverbWet: 24,
                         delayTime: 0.024, feedback: 0, delayWet: 10,
                         tone: [0, 0, -1, 0, 0, 0, 1, 1, 2, 1], preamp: -2))

    static let qqPanorama = SoundEffectPreset(
        id: "qqPanorama", name: "QQ音乐全景声",
        subtitle: "人声清晰、低频饱满的全景声场",
        icon: "viewfinder",
        profile: profile(reverb: .largeHall, reverbWet: 20,
                         delayTime: 0.028, feedback: 0, delayWet: 9,
                         tone: [2, 2, 1, 0, 0, 0, 1, 1, 2, 2], preamp: -2))

    static let whaleCloud = SoundEffectPreset(
        id: "whaleCloud", name: "网易云鲸云音效",
        subtitle: "沉浸环绕与柔和氛围，耐听不轰头",
        icon: "cloud.fill",
        profile: profile(reverb: .cathedral, reverbWet: 18,
                         delayTime: 0.03, feedback: 2, delayWet: 7,
                         tone: [2, 2, 1, 0, 0, 0, 0, 1, 2, 2], preamp: -2))

    // MARK: - Everyday effects

    static let live = SoundEffectPreset(
        id: "live", name: "现场",
        subtitle: "现场录音风格：人声居中、乐队宽展、厅堂尾韵",
        icon: "music.mic",
        profile: profile(reverb: .largeHall2, reverbWet: 20,
                         delayTime: 0.11, feedback: 8, delayWet: 5,
                         tone: [-2, -1, 0, 0, 1, 3, 4, 3, 2, 1], preamp: -2))

    static let concertHall = SoundEffectPreset(
        id: "hall", name: "音乐厅",
        subtitle: "宽阔大厅混响，沉浸式空间感",
        icon: "building.columns",
        profile: profile(reverb: .largeHall2, reverbWet: 22,
                         delayTime: 0.09, feedback: 8, delayWet: 5,
                         tone: [0, 0, 0, 0, 0, 0, 0, 1, 1, 1], preamp: -1))

    static let vocal = SoundEffectPreset(
        id: "vocal", name: "清澈人声",
        subtitle: "突出人声频段，削弱浑浊低频",
        icon: "person.wave.2",
        profile: profile(reverb: .plate, reverbWet: 5,
                         tone: [-3, -2, -1, -1, 0, 2, 3, 3, 1, 0], preamp: -1))

    static let bass = SoundEffectPreset(
        id: "bass", name: "超重低音",
        subtitle: "强化下潜与低频冲击力",
        icon: "speaker.wave.3.fill",
        profile: profile(tone: [5, 5, 4, 2, 1, 0, 0, 0, 0, 0], preamp: -4))

    static let dreamy = SoundEffectPreset(
        id: "dreamy", name: "空灵",
        subtitle: "长混响与延时，营造空灵感",
        icon: "sparkles",
        profile: profile(reverb: .cathedral, reverbWet: 26,
                         delayTime: 0.12, feedback: 12, delayWet: 8,
                         tone: [0, 0, 0, 0, 0, 0, 1, 1, 1, 2], preamp: -2))

    static let night = SoundEffectPreset(
        id: "night", name: "夜深人静",
        subtitle: "低频收敛、人声靠前、轻柔空灵",
        icon: "moon.stars.fill",
        profile: profile(reverb: .largeHall2, reverbWet: 14,
                         delayTime: 0.07, feedback: 4, delayWet: 4,
                         tone: [-5, -4, -2, -1, 1, 3, 4, 3, 2, 2], preamp: -2))

    static let retro = SoundEffectPreset(
        id: "retro", name: "复古留声机",
        subtitle: "窄频带与轻微混响，复古质感",
        icon: "radio",
        profile: profile(reverb: .mediumRoom, reverbWet: 4,
                         tone: [-7, -5, -2, 0, 1, 1, 1, 0, -2, -5], preamp: 1))

    static let referenceVocal = SoundEffectPreset(
        id: "referenceVocal", name: "参考人声空灵",
        subtitle: "人声前置、空气感与柔和长尾",
        icon: "mic.fill",
        profile: profile(reverb: .largeHall2, reverbWet: 20,
                         delayTime: 0.09, feedback: 6, delayWet: 7,
                         tone: [-4, -3, -1, 0, 1, 3, 4, 3, 2, 2], preamp: -2))

    static let immersiveLive = SoundEffectPreset(
        id: "immersiveLive", name: "沉浸现场",
        subtitle: "厚暖人声、宽声场与长混响尾音",
        icon: "music.note.house.fill",
        profile: profile(reverb: .largeHall2, reverbWet: 24,
                         delayTime: 0.09, feedback: 7, delayWet: 7,
                         tone: [3, 3, 2, 1, 1, 3, 3, 2, 2, 1], preamp: -3))

    static let all: [SoundEffectPreset] = [
        .off, .airpods4,
        .burmester, .bowersWilkins, .markLevinson, .bangOlufsen,
        .harmanKardon, .bose, .meridian, .dynaudio,
        .surround, .eightD, .spatialAudio, .dolbyAtmos, .qqPanorama, .whaleCloud,
        .live, .concertHall, .vocal, .bass, .dreamy, .night, .referenceVocal, .immersiveLive, .retro
    ]

    static func preset(withID id: String) -> SoundEffectPreset? {
        all.first { $0.id == id }
    }

    static func presets(in category: SoundEffectCategory) -> [SoundEffectPreset] {
        all.filter { $0.category == category }
    }

    private static func profile(
        reverb: SoundEffectReverb = .none, reverbWet: Float = 0,
        delayTime: Float = 0, feedback: Float = 0, delayWet: Float = 0,
        tone: [Float] = Array(repeating: 0, count: EqualizerConfiguration.bandCount),
        preamp: Float = 0, panDepth: Float = 0, panRateHz: Float = 0
    ) -> SoundEffectProfile {
        // max/min pass NaN through on some paths; a NaN wet mix
        // reaching AVAudioUnitReverb silences the chain.
        func clamped(_ value: Float, _ range: ClosedRange<Float>) -> Float {
            value.isFinite ? max(range.lowerBound, min(range.upperBound, value)) : 0
        }
        return SoundEffectProfile(
            reverb: reverb,
            reverbWetDryMix: clamped(reverbWet, 0...100),
            delayTime: clamped(delayTime, 0...2),
            delayFeedback: clamped(feedback, -100...100),
            delayWetDryMix: clamped(delayWet, 0...100),
            toneGains: EqualizerConfiguration.normalizedGains(tone),
            tonePreamp: EqualizerConfiguration.clampedPreamp(preamp),
            panDepth: clamped(panDepth, 0...1),
            panRateHz: clamped(panRateHz, 0...0.2))
    }
}

struct SoundEffectConfiguration: Equatable, Sendable {
    var presetID: String
    var intensity: Float

    init(presetID: String = SoundEffectPreset.offID, intensity: Float = 1) {
        self.presetID = SoundEffectPreset.preset(withID: presetID) != nil ? presetID : SoundEffectPreset.offID
        self.intensity = SoundEffectConfiguration.clampedIntensity(intensity)
    }

    static func clampedIntensity(_ value: Float) -> Float {
        // Non-finite is corruption, not a request for full effect:
        // transparent (0), matching NaN gain/profile handling.
        guard value.isFinite else { return 0 }
        return max(0, min(1, value))
    }

    var preset: SoundEffectPreset {
        SoundEffectPreset.preset(withID: presetID) ?? .off
    }

    var isEnabled: Bool {
        preset.id != SoundEffectPreset.offID && intensity > 0.001
    }
}

/// Shared sound-effect state. Changes publish immediately so the active audio
/// player can update its effect units live without restarting playback.
@MainActor
final class SoundEffectSettings: ObservableObject {
    static let shared = SoundEffectSettings()

    private enum Keys {
        static let preset = "soundEffect.preset"
        static let intensity = "soundEffect.intensity"
    }

    @Published var configuration: SoundEffectConfiguration {
        didSet { persist() }
    }

    private let defaults: UserDefaults

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        let presetID = defaults.string(forKey: Keys.preset) ?? SoundEffectPreset.offID
        let intensity = (defaults.object(forKey: Keys.intensity) as? NSNumber)?.floatValue ?? 1
        self.configuration = SoundEffectConfiguration(presetID: presetID, intensity: intensity)
    }

    var activePresetName: String {
        configuration.isEnabled ? configuration.preset.name : "关闭"
    }

    var isActive: Bool { configuration.isEnabled }

    func select(_ preset: SoundEffectPreset) {
        // Mutating presetID directly bypassed the configuration
        // initializer's validation: an unknown preset (stale chip,
        // renamed id) persisted as-is, fell back to .off for
        // playback, yet left the intensity slider enabled and no
        // card selected until the next launch silently reset it.
        guard SoundEffectPreset.preset(withID: preset.id) != nil else { return }
        var next = configuration
        next.presetID = preset.id
        if preset.id != SoundEffectPreset.offID, next.intensity <= 0.001 {
            next.intensity = 1
        }
        configuration = next
    }

    func setIntensity(_ intensity: Float) {
        var next = configuration
        next.intensity = SoundEffectConfiguration.clampedIntensity(intensity)
        configuration = next
    }

    func reset() {
        configuration = SoundEffectConfiguration()
    }

    private func persist() {
        defaults.set(configuration.presetID, forKey: Keys.preset)
        defaults.set(configuration.intensity, forKey: Keys.intensity)
    }
}
