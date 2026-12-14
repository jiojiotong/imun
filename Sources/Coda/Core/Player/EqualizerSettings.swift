import Combine
import Foundation

/// User-facing ten-band graphic equalizer values. Pure data so both the
/// settings UI and the audio chain read the same snapshot.
struct EqualizerConfiguration: Equatable, Sendable {
    static let bandCount = 10
    static let frequencies: [Float] = [31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
    static let gainRange: ClosedRange<Float> = -12...12
    static let preampRange: ClosedRange<Float> = -12...6

    var enabled: Bool
    var gains: [Float]
    var preamp: Float

    init(enabled: Bool = false,
         gains: [Float] = Array(repeating: 0, count: EqualizerConfiguration.bandCount),
         preamp: Float = 0) {
        self.enabled = enabled
        self.gains = EqualizerConfiguration.normalizedGains(gains)
        self.preamp = EqualizerConfiguration.clampedPreamp(preamp)
    }

    static func normalizedGains(_ gains: [Float]) -> [Float] {
        var result = Array(repeating: Float(0), count: bandCount)
        for index in 0..<min(gains.count, bandCount) {
            result[index] = clampedGain(gains[index])
        }
        return result
    }

    static func clampedGain(_ gain: Float) -> Float {
        let rounded = gain.isFinite ? gain.rounded() : 0
        return max(gainRange.lowerBound, min(gainRange.upperBound, rounded))
    }

    static func clampedPreamp(_ preamp: Float) -> Float {
        let rounded = preamp.isFinite ? preamp.rounded() : 0
        return max(preampRange.lowerBound, min(preampRange.upperBound, rounded))
    }
}

/// A named graphic-EQ curve. `preamp` keeps boosted curves from clipping.
struct EqualizerPreset: Identifiable, Equatable, Sendable {
    let id: String
    let name: String
    let gains: [Float]
    let preamp: Float

    static let flat = EqualizerPreset(
        id: "flat", name: "原声",
        gains: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0], preamp: 0)
    /// AirPods 4 ANC is an open-fit design: a little low-end compensation
    /// restores body, while a small high-end trim keeps the already crisp
    /// treble relaxed at ANC listening volume.
    static let airpods4 = EqualizerPreset(
        id: "airpods4", name: "AirPods 4 降噪",
        gains: [3, 3, 2, 0, 0, 0, 0, -1, -2, -1], preamp: -2)
    static let pop = EqualizerPreset(
        id: "pop", name: "流行",
        gains: [-2, -1, 0, 2, 4, 4, 2, 0, -1, -2], preamp: -2)
    static let rock = EqualizerPreset(
        id: "rock", name: "摇滚",
        gains: [5, 4, 2, 0, -1, -1, 0, 2, 4, 5], preamp: -3)
    static let jazz = EqualizerPreset(
        id: "jazz", name: "爵士",
        gains: [4, 3, 1, 2, -1, -1, 0, 1, 3, 4], preamp: -2)
    static let classical = EqualizerPreset(
        id: "classical", name: "古典",
        gains: [4, 3, 1, 0, 0, 0, -1, 1, 3, 4], preamp: -2)
    static let vocal = EqualizerPreset(
        id: "vocal", name: "人声",
        gains: [-3, -2, 0, 2, 4, 4, 3, 2, 0, -1], preamp: -2)
    static let bass = EqualizerPreset(
        id: "bass", name: "低音增强",
        gains: [8, 7, 5, 3, 1, 0, 0, 0, 0, 0], preamp: -4)
    static let treble = EqualizerPreset(
        id: "treble", name: "高音增强",
        gains: [0, 0, 0, 0, 0, 1, 3, 5, 7, 8], preamp: -3)
    static let electronic = EqualizerPreset(
        id: "electronic", name: "电子",
        gains: [5, 4, 2, 0, -2, 1, 2, 4, 5, 5], preamp: -3)

    // Additional curves from FineTune (10.4k stars) and eqMac's default
    // presets: speech clarity, late-night listening and common music/media
    // profiles. Kept inside ±12 dB with a small preamp trim for boosted curves.
    static let vocalClarity = EqualizerPreset(
        id: "vocalClarity", name: "人声清晰",
        gains: [-4, -2, -1, -3, 0, 2, 4, 4, 1, 0], preamp: -1)
    static let podcast = EqualizerPreset(
        id: "podcast", name: "播客",
        gains: [-6, -4, -2, -1, 0, 2, 4, 3, 1, 0], preamp: -1)
    static let loudness = EqualizerPreset(
        id: "loudness", name: "响度",
        gains: [5, 4, 2, 0, -2, -2, 0, 2, 4, 5], preamp: -2)
    static let lateNight = EqualizerPreset(
        id: "lateNight", name: "深夜",
        gains: [-6, -4, -2, 0, 0, 1, 2, 2, 1, 0], preamp: 0)
    static let dance = EqualizerPreset(
        id: "dance", name: "舞曲",
        gains: [5, 7, 5, 0, 2, 4, 6, 5, 4, 0], preamp: -3)
    static let hipHop = EqualizerPreset(
        id: "hipHop", name: "嘻哈",
        gains: [6, 5, 4, 0, -1, 0, 2, 3, 4, 3], preamp: -2)
    static let acoustic = EqualizerPreset(
        id: "acoustic", name: "原声吉他",
        gains: [0, 1, 2, 2, 1, 0, 1, 2, 2, 1], preamp: -1)
    static let movie = EqualizerPreset(
        id: "movie", name: "电影",
        gains: [4, 4, 3, -1, -1, 1, 3, 3, 2, 1], preamp: -2)

    static let all: [EqualizerPreset] = [
        .flat, .airpods4, .pop, .rock, .jazz, .classical, .vocal, .vocalClarity, .podcast,
        .bass, .treble, .loudness, .lateNight, .dance, .electronic,
        .hipHop, .acoustic, .movie
    ]

    static func preset(withID id: String) -> EqualizerPreset? {
        all.first { $0.id == id }
    }
}

/// Shared equalizer state. Changes publish immediately so the active audio
/// player can update its EQ bands live without restarting playback.
@MainActor
final class EqualizerSettings: ObservableObject {
    static let shared = EqualizerSettings()
    static let customPresetID = "custom"

    private enum Keys {
        static let enabled = "equalizer.enabled"
        static let gains = "equalizer.gains"
        static let preamp = "equalizer.preamp"
        static let preset = "equalizer.preset"
    }

    @Published var configuration: EqualizerConfiguration {
        didSet { persist() }
    }
    @Published private(set) var selectedPresetID: String {
        didSet { defaults.set(selectedPresetID, forKey: Keys.preset) }
    }

    private let defaults: UserDefaults

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        let storedGains: [Float] = (defaults.array(forKey: Keys.gains) ?? [])
            .compactMap { ($0 as? NSNumber)?.floatValue }
        let storedPreamp = (defaults.object(forKey: Keys.preamp) as? NSNumber)?.floatValue ?? 0
        self.configuration = EqualizerConfiguration(
            enabled: defaults.bool(forKey: Keys.enabled),
            gains: storedGains,
            preamp: storedPreamp)
        let storedPreset = defaults.string(forKey: Keys.preset) ?? EqualizerPreset.flat.id
        if EqualizerPreset.preset(withID: storedPreset) != nil || storedPreset == Self.customPresetID {
            self.selectedPresetID = storedPreset
        } else {
            self.selectedPresetID = EqualizerPreset.flat.id
        }
    }

    var activePresetName: String {
        if !configuration.enabled { return "关闭" }
        if selectedPresetID == Self.customPresetID { return "自定义" }
        return EqualizerPreset.preset(withID: selectedPresetID)?.name ?? "自定义"
    }

    func setEnabled(_ enabled: Bool) {
        guard configuration.enabled != enabled else { return }
        configuration.enabled = enabled
    }

    func select(_ preset: EqualizerPreset) {
        var next = configuration
        next.gains = EqualizerConfiguration.normalizedGains(preset.gains)
        next.preamp = EqualizerConfiguration.clampedPreamp(preset.preamp)
        // Picking a real curve is an explicit request to hear it; leaving the
        // switch off here would silently do nothing.
        if preset.id != EqualizerPreset.flat.id { next.enabled = true }
        configuration = next
        selectedPresetID = preset.id
    }

    func setGain(_ gain: Float, band: Int) {
        guard configuration.gains.indices.contains(band) else { return }
        var next = configuration
        next.gains[band] = EqualizerConfiguration.clampedGain(gain)
        configuration = next
        if selectedPresetID != Self.customPresetID { selectedPresetID = Self.customPresetID }
    }

    func setPreamp(_ preamp: Float) {
        var next = configuration
        next.preamp = EqualizerConfiguration.clampedPreamp(preamp)
        configuration = next
        if selectedPresetID != Self.customPresetID { selectedPresetID = Self.customPresetID }
    }

    func reset() {
        var next = configuration
        next.gains = EqualizerConfiguration.normalizedGains(EqualizerPreset.flat.gains)
        next.preamp = EqualizerPreset.flat.preamp
        configuration = next
        selectedPresetID = EqualizerPreset.flat.id
    }

    private func persist() {
        defaults.set(configuration.enabled, forKey: Keys.enabled)
        defaults.set(configuration.gains, forKey: Keys.gains)
        defaults.set(configuration.preamp, forKey: Keys.preamp)
    }
}
