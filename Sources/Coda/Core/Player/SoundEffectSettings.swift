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
/// reverb tail. Reference curves follow FineTune's presets (10.4k stars) and
/// eqMac's default presets (6.8k stars).
struct SoundEffectProfile: Equatable, Sendable {
    var reverb: SoundEffectReverb
    var reverbWetDryMix: Float
    var delayTime: Float
    var delayFeedback: Float
    var delayWetDryMix: Float
    var toneGains: [Float]
    var tonePreamp: Float
}

struct SoundEffectPreset: Identifiable, Equatable, Sendable {
    let id: String
    let name: String
    let subtitle: String
    let icon: String
    let profile: SoundEffectProfile

    static let offID = "off"

    static let off = SoundEffectPreset(
        id: "off", name: "原声", subtitle: "关闭音效，保持原汁原味",
        icon: "speaker.slash", profile: profile())

    /// A warm, full-bodied, silky-highs presentation with a wide but tidy
    /// hall tail: the "Burmester-style" signature many listeners expect from
    /// premium car audio. Gentle overlapping bands keep it smooth rather than
    /// V-shaped or harsh.
    static let burmester = SoundEffectPreset(
        id: "burmester", name: "柏林之声",
        subtitle: "温暖饱满、通透细腻的豪华空间感",
        icon: "crown.fill",
        profile: profile(reverb: .largeHall2, reverbWet: 16,
                         delayTime: 0.02, feedback: 0, delayWet: 6,
                         tone: [3, 3, 2, 1, 0, 0, 1, 1, 2, 2], preamp: -2))

    // Curves are deliberately gentler than the first pass: adjacent one-octave
    // bands overlap, so large neighbouring boosts used to stack up to well over
    // +10 dB and clip. Wet mixes stay in a musical range; feedback is kept at
    // zero for the short widening delay so it reads as space, not echo.
    static let surround = SoundEffectPreset(
        id: "surround", name: "3D环绕",
        subtitle: "宽阔空间感与轻微环绕延时",
        icon: "dot.radiowaves.left.and.right",
        profile: profile(reverb: .largeHall, reverbWet: 18,
                         delayTime: 0.02, feedback: 0, delayWet: 8,
                         tone: [0, 0, 0, 0, 0, 0, 1, 1, 1, 1], preamp: -1))

    static let live = SoundEffectPreset(
        id: "live", name: "现场",
        subtitle: "适度临场混响，保留清晰度",
        icon: "music.mic",
        profile: profile(reverb: .mediumHall, reverbWet: 15,
                         delayTime: 0.075, feedback: 6, delayWet: 5,
                         tone: [-1, 0, 0, 1, 1, 1, 1, 0, 0, 0]))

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
        subtitle: "压低低频、保留细节，适合夜间",
        icon: "moon.stars.fill",
        profile: profile(tone: [-4, -3, -1, 0, 0, 1, 1, 1, 0, 0]))

    static let retro = SoundEffectPreset(
        id: "retro", name: "复古留声机",
        subtitle: "窄频带与轻微混响，复古质感",
        icon: "radio",
        profile: profile(reverb: .mediumRoom, reverbWet: 4,
                         tone: [-7, -5, -2, 0, 1, 1, 1, 0, -2, -5], preamp: 1))

    static let all: [SoundEffectPreset] = [
        .off, .burmester, .surround, .live, .concertHall, .vocal, .bass, .dreamy, .night, .retro
    ]

    static func preset(withID id: String) -> SoundEffectPreset? {
        all.first { $0.id == id }
    }

    private static func profile(
        reverb: SoundEffectReverb = .none, reverbWet: Float = 0,
        delayTime: Float = 0, feedback: Float = 0, delayWet: Float = 0,
        tone: [Float] = Array(repeating: 0, count: EqualizerConfiguration.bandCount),
        preamp: Float = 0
    ) -> SoundEffectProfile {
        SoundEffectProfile(
            reverb: reverb,
            reverbWetDryMix: max(0, min(100, reverbWet)),
            delayTime: max(0, min(2, delayTime)),
            delayFeedback: max(-100, min(100, feedback)),
            delayWetDryMix: max(0, min(100, delayWet)),
            toneGains: EqualizerConfiguration.normalizedGains(tone),
            tonePreamp: EqualizerConfiguration.clampedPreamp(preamp))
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
        guard value.isFinite else { return 1 }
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
