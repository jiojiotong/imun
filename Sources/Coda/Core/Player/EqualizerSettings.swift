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
struct EqualizerPreset: Identifiable, Equatable, Sendable, Codable {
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

/// Whether the current audio route really is a lone AirPods 4.
///
/// The recommendation used to substring-match the joined names of
/// every output: an AirPlay speaker renamed "AirPods 4 客厅", a
/// multi-output route that merely included the AirPods alongside
/// another sink (the curve would colour both), or a future
/// "AirPods 40" all counted. Require exactly one output, on a
/// Bluetooth port, whose name carries "airpods" as its own word
/// followed by a standalone "4".
enum AirPods4Route {
    struct Output: Equatable, Sendable {
        let name: String
        let isBluetooth: Bool
    }

    static func isAirPods4(outputs: [Output]) -> Bool {
        guard outputs.count == 1, let output = outputs.first, output.isBluetooth else {
            return false
        }
        let name = output.name.lowercased()
        var searchFrom = name.startIndex
        while let hit = name.range(of: "airpods", range: searchFrom..<name.endIndex) {
            // "airpods" must start a word, not end one ("myairpods").
            let before = hit.lowerBound == name.startIndex
                ? nil : name[name.index(before: hit.lowerBound)]
            // A CJK character before it ("小明的AirPods 4") is a
            // word boundary too; only ASCII letters/digits glue.
            let startsWord = before.map { !($0.isASCII && ($0.isLetter || $0.isNumber)) } ?? true
            var cursor = hit.upperBound
            while cursor < name.endIndex, name[cursor] == " " || name[cursor] == "-" {
                cursor = name.index(after: cursor)
            }
            if startsWord, cursor < name.endIndex, name[cursor] == "4" {
                let after = name.index(after: cursor)
                // A standalone 4: "AirPods 40" / "AirPods 4s" are
                // different (or renamed) hardware.
                if after == name.endIndex
                    || (name[after] != "." && !name[after].isNumber
                        && !(name[after].isASCII && name[after].isLetter)) {
                    return true
                }
            }
            searchFrom = hit.upperBound
        }
        return false
    }
}

/// Shared equalizer state. Changes publish immediately so the active audio
/// player can update its EQ bands live without restarting playback.
@MainActor
final class EqualizerSettings: ObservableObject {
    static let shared = EqualizerSettings()
    nonisolated static let customPresetID = "custom"
    /// Custom presets persist as one UserDefaults blob re-encoded
    /// on every slider edit of the selected preset; unbounded
    /// growth made that write (and the chip row) heavier forever.
    nonisolated static let maximumCustomPresets = 64

    private enum Keys {
        static let enabled = "equalizer.enabled"
        static let gains = "equalizer.gains"
        static let preamp = "equalizer.preamp"
        static let preset = "equalizer.preset"
        static let customPresets = "equalizer.customPresets"
        static let hiddenBuiltInPresets = "equalizer.hiddenBuiltInPresets"
    }

    @Published var configuration: EqualizerConfiguration {
        didSet { persist() }
    }
    @Published private(set) var selectedPresetID: String {
        didSet { defaults.set(selectedPresetID, forKey: Keys.preset) }
    }
    @Published private(set) var customPresets: [EqualizerPreset]
    @Published private(set) var hiddenBuiltInPresetIDs: Set<String>

    private let defaults: UserDefaults

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        // Map, not compactMap: dropping a non-number entry shifted
        // every later band one slot left.
        let storedGains: [Float] = (defaults.array(forKey: Keys.gains) ?? [])
            .map { ($0 as? NSNumber)?.floatValue ?? 0 }
        let storedPreamp = (defaults.object(forKey: Keys.preamp) as? NSNumber)?.floatValue ?? 0
        var initialConfiguration = EqualizerConfiguration(
            enabled: defaults.bool(forKey: Keys.enabled),
            gains: storedGains,
            preamp: storedPreamp)
        // Migrate a persisted enabled-but-flat state (selecting
        // 原声 used to leave the switch on): flat means off.
        if initialConfiguration.gains.allSatisfy({ $0 == 0 }),
           initialConfiguration.preamp == 0 {
            initialConfiguration.enabled = false
        }
        self.configuration = initialConfiguration
        let decodedCustomPresets: [EqualizerPreset]
        if let data = defaults.data(forKey: Keys.customPresets),
           let decoded = try? JSONDecoder().decode([EqualizerPreset].self, from: data) {
            // Cap and sanitize on load too: a blob written by a
            // build without the cap (or hand-edited) must not
            // resurrect hundreds of presets / oversized names.
            var seenPresetIDs: Set<String> = []
            decodedCustomPresets = decoded
                .filter { $0.id.hasPrefix(Self.customPresetID + ".") }
                // Duplicate ids break ForEach identity and made
                // rename/delete hit only the first copy.
                .filter { seenPresetIDs.insert($0.id).inserted }
                .prefix(Self.maximumCustomPresets)
                .map { preset in
                    EqualizerPreset(
                        id: preset.id,
                        name: Self.normalizedPresetName(preset.name),
                        gains: EqualizerConfiguration.normalizedGains(preset.gains),
                        preamp: EqualizerConfiguration.clampedPreamp(preset.preamp))
                }
                .filter { !$0.name.isEmpty }
        } else {
            decodedCustomPresets = []
        }
        self.customPresets = decodedCustomPresets
        let hiddenBuiltIns = Set(defaults.stringArray(forKey: Keys.hiddenBuiltInPresets) ?? [])
            .intersection(Set(EqualizerPreset.all.map(\.id)))
        self.hiddenBuiltInPresetIDs = hiddenBuiltIns
        let storedPreset = defaults.string(forKey: Keys.preset) ?? EqualizerPreset.flat.id
        if (EqualizerPreset.preset(withID: storedPreset) != nil
                && !hiddenBuiltIns.contains(storedPreset))
            || decodedCustomPresets.contains(where: { $0.id == storedPreset })
            || storedPreset == Self.customPresetID {
            self.selectedPresetID = storedPreset
        } else {
            self.selectedPresetID = EqualizerPreset.flat.id
            // The stored curve belonged to a hidden/unknown preset:
            // falling back to flat's name while keeping that curve
            // loaded reported 原声 and played the hidden curve.
            self.configuration = EqualizerConfiguration(enabled: false)
        }
    }

    var activePresetName: String {
        if !configuration.enabled { return "关闭" }
        if selectedPresetID == Self.customPresetID { return "自定义" }
        if let custom = customPresets.first(where: { $0.id == selectedPresetID }) {
            return custom.name
        }
        return EqualizerPreset.preset(withID: selectedPresetID)?.name ?? "自定义"
    }

    var allPresets: [EqualizerPreset] {
        EqualizerPreset.all.filter { !hiddenBuiltInPresetIDs.contains($0.id) } + customPresets
    }

    func isCustomPreset(_ preset: EqualizerPreset) -> Bool {
        preset.id.hasPrefix(Self.customPresetID + ".")
    }

    var canSaveCustomPreset: Bool {
        customPresets.count < Self.maximumCustomPresets
    }

    @discardableResult
    func saveCustomPreset(named name: String) -> Bool {
        saveCustomPreset(named: name, gains: configuration.gains,
                         preamp: configuration.preamp)
    }

    /// Saves another preset's curve (the chip context menu's
    /// "以此为基础保存"): that used to save whatever curve was
    /// currently loaded, not the preset the menu was opened on.
    @discardableResult
    func saveCustomPreset(named name: String, basedOn base: EqualizerPreset) -> Bool {
        // Load the base curve too: the saved preset becomes the
        // selection, so leaving the old curve loaded made the
        // first slider edit overwrite the copy with the old sound.
        // Only after the save succeeds, though: loading it first
        // changed what the listener hears even when the save was
        // rejected (blank name, preset cap reached).
        var next = configuration
        next.gains = EqualizerConfiguration.normalizedGains(base.gains)
        next.preamp = EqualizerConfiguration.clampedPreamp(base.preamp)
        // Saving a copy of the flat curve must not switch the EQ
        // on: flat means off everywhere else (select/reset/init).
        next.enabled = !(next.gains.allSatisfy { $0 == 0 } && next.preamp == 0)
        guard saveCustomPreset(named: name, gains: next.gains, preamp: next.preamp) else {
            return false
        }
        configuration = next
        return true
    }

    private func saveCustomPreset(named name: String, gains: [Float], preamp: Float) -> Bool {
        let clean = normalizedPresetName(name)
        guard !clean.isEmpty, canSaveCustomPreset else { return false }
        let preset = EqualizerPreset(
            id: "\(Self.customPresetID).\(UUID().uuidString)",
            name: clean,
            gains: gains,
            preamp: preamp)
        customPresets.append(preset)
        persistCustomPresets()
        selectedPresetID = preset.id
        configuration.enabled = !(gains.allSatisfy { $0 == 0 } && preamp == 0)
        return true
    }

    @discardableResult
    func renameCustomPreset(id: String, to name: String) -> Bool {
        let clean = normalizedPresetName(name)
        guard !clean.isEmpty, let index = customPresets.firstIndex(where: { $0.id == id }) else { return false }
        customPresets[index] = EqualizerPreset(
            id: id, name: clean,
            gains: customPresets[index].gains,
            preamp: customPresets[index].preamp)
        persistCustomPresets()
        return true
    }

    func overwriteCustomPreset(id: String) {
        guard let index = customPresets.firstIndex(where: { $0.id == id }) else { return }
        customPresets[index] = EqualizerPreset(
            id: id, name: customPresets[index].name,
            gains: configuration.gains,
            preamp: configuration.preamp)
        persistCustomPresets()
        selectedPresetID = id
        configuration.enabled = !(configuration.gains.allSatisfy { $0 == 0 }
            && configuration.preamp == 0)
    }

    func deleteCustomPreset(id: String) {
        guard let index = customPresets.firstIndex(where: { $0.id == id }) else { return }
        customPresets.remove(at: index)
        persistCustomPresets()
        if selectedPresetID == id { reset() }
    }

    func deletePreset(id: String) {
        if isCustomPresetID(id) {
            deleteCustomPreset(id: id)
            return
        }
        guard EqualizerPreset.preset(withID: id) != nil else { return }
        hiddenBuiltInPresetIDs.insert(id)
        persistHiddenBuiltIns()
        guard selectedPresetID == id else { return }
        // Deleting flat itself while it is selected (EQ off)
        // must not "fall back" to a real curve and switch the
        // EQ on unasked.
        if id == EqualizerPreset.flat.id {
            configuration = EqualizerConfiguration(enabled: false)
            selectedPresetID = Self.customPresetID
            return
        }
        // Prefer a real curve: the first non-hidden preset is
        // flat, so deleting the selected curve silently turned
        // the EQ off instead of moving to another preset.
        let visible = EqualizerPreset.all.filter { !hiddenBuiltInPresetIDs.contains($0.id) }
        if let fallback = visible.first(where: { $0.id != EqualizerPreset.flat.id }) ?? visible.first {
            select(fallback)
        } else {
            configuration = EqualizerConfiguration(enabled: false)
            selectedPresetID = Self.customPresetID
        }
    }

    func restoreBuiltInPreset(id: String) {
        guard EqualizerPreset.preset(withID: id) != nil else { return }
        hiddenBuiltInPresetIDs.remove(id)
        persistHiddenBuiltIns()
    }

    func restoreAllBuiltInPresets() {
        hiddenBuiltInPresetIDs.removeAll()
        persistHiddenBuiltIns()
    }

    private func isCustomPresetID(_ id: String) -> Bool {
        id.hasPrefix(Self.customPresetID + ".")
    }

    private func persistHiddenBuiltIns() {
        defaults.set(Array(hiddenBuiltInPresetIDs).sorted(), forKey: Keys.hiddenBuiltInPresets)
    }

    private func normalizedPresetName(_ name: String) -> String {
        Self.normalizedPresetName(name)
    }

    /// One line, no control characters: a pasted name carrying a
    /// newline/tab rendered as a two-line chip and broke the
    /// preset row's alignment; the load path must apply the same
    /// rule or a hand-edited blob resurrects it.
    nonisolated static func normalizedPresetName(_ name: String) -> String {
        let flattened = name.unicodeScalars.map { scalar -> Character in
            // Format controls (bidi overrides, zero-width) are not
            // in .controlCharacters and spoofed chip text order.
            CharacterSet.controlCharacters.contains(scalar)
                || scalar.properties.generalCategory == .format ? " " : Character(scalar)
        }
        return String(String(flattened)
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .prefix(32))
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func persistCustomPresets() {
        if let data = try? JSONEncoder().encode(customPresets) {
            defaults.set(data, forKey: Keys.customPresets)
        }
    }

    func setEnabled(_ enabled: Bool) {
        guard configuration.enabled != enabled else { return }
        configuration.enabled = enabled
    }

    func select(_ preset: EqualizerPreset) {
        // A fabricated/stale preset (unknown id, or a custom preset
        // deleted since its chip was built) must not become the
        // selection: it persisted, no chip showed selected, and the
        // next launch silently fell back to flat with its curve
        // still loaded. Use the canonical stored preset, not the
        // caller's copy, so a mutated curve cannot ride a known id.
        guard let canonical = EqualizerPreset.preset(withID: preset.id)
                ?? customPresets.first(where: { $0.id == preset.id }) else { return }
        let preset = canonical
        // Selecting a hidden built-in (e.g. the AirPods 4
        // recommendation after the user deleted that chip) left
        // selectedPresetID pointing at a preset no chip shows, and
        // the next launch silently fell back to flat with the
        // hidden curve still loaded.
        if hiddenBuiltInPresetIDs.remove(preset.id) != nil {
            persistHiddenBuiltIns()
        }
        var next = configuration
        next.gains = EqualizerConfiguration.normalizedGains(preset.gains)
        next.preamp = EqualizerConfiguration.clampedPreamp(preset.preamp)
        // Picking a real curve is an explicit request to hear it; leaving the
        // switch off here would silently do nothing. Flat is the
        // opposite: "原声" means the EQ unit is off (as reset()
        // already treats it), not an enabled all-zero curve still
        // running through the chain and reporting 原声 for 关闭.
        // Flat by curve, not by id: a custom preset saved from the
        // flat curve enabled an all-zero EQ (save/overwrite already
        // treat flat as off).
        next.enabled = !(next.gains.allSatisfy { $0 == 0 } && next.preamp == 0)
        configuration = next
        selectedPresetID = preset.id
    }

    func selectPreset(id: String) {
        if let preset = EqualizerPreset.preset(withID: id) {
            select(preset)
        } else if let preset = customPresets.first(where: { $0.id == id }) {
            select(preset)
        }
    }

    func setGain(_ gain: Float, band: Int) {
        guard configuration.gains.indices.contains(band) else { return }
        var next = configuration
        next.gains[band] = EqualizerConfiguration.clampedGain(gain)
        applyEditedConfiguration(next)
    }

    func setPreamp(_ preamp: Float) {
        var next = configuration
        next.preamp = EqualizerConfiguration.clampedPreamp(preamp)
        applyEditedConfiguration(next)
    }

    private func applyEditedConfiguration(_ next: EqualizerConfiguration) {
        let previousID = selectedPresetID
        configuration = next
        if let index = customPresets.firstIndex(where: { $0.id == previousID }) {
            let current = customPresets[index]
            customPresets[index] = EqualizerPreset(
                id: current.id, name: current.name,
                gains: next.gains, preamp: next.preamp)
            persistCustomPresets()
        } else if previousID != Self.customPresetID {
            // Built-in curves are never modified in place. Slider edits form
            // an unsaved draft until the user gives the curve a name.
            selectedPresetID = Self.customPresetID
        }
    }

    func reset() {
        var next = configuration
        next.gains = EqualizerConfiguration.normalizedGains(EqualizerPreset.flat.gains)
        next.preamp = EqualizerPreset.flat.preamp
        // Reset means off, not an enabled flat curve still running
        // through the EQ unit (and reporting 原声 instead of 关闭).
        next.enabled = false
        configuration = next
        selectedPresetID = hiddenBuiltInPresetIDs.contains(EqualizerPreset.flat.id)
            ? Self.customPresetID : EqualizerPreset.flat.id
    }

    private func persist() {
        defaults.set(configuration.enabled, forKey: Keys.enabled)
        defaults.set(configuration.gains, forKey: Keys.gains)
        defaults.set(configuration.preamp, forKey: Keys.preamp)
    }
}
