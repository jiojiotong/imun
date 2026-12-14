import Foundation
import Testing
@testable import CodaCore

@Suite("Equalizer tests")
@MainActor
struct EqualizerTests {
    @Test func gainsAndPreampAreClampedToTheBandCount() {
        let configuration = EqualizerConfiguration(
            gains: [20, -30, 3.4, 1, 2], preamp: 99)
        #expect(configuration.gains.count == EqualizerConfiguration.bandCount)
        #expect(configuration.gains[0] == 12)
        #expect(configuration.gains[1] == -12)
        #expect(configuration.gains[2] == 3)
        #expect(configuration.gains[3] == 1)
        #expect(configuration.gains[4] == 2)
        #expect(configuration.gains[5] == 0)
        #expect(configuration.gains[9] == 0)
        #expect(configuration.preamp == 6)
        #expect(EqualizerConfiguration.clampedPreamp(-99) == -12)
    }

    @Test func everyPresetCoversAllBandsWithinRange() {
        for preset in EqualizerPreset.all {
            #expect(preset.gains.count == EqualizerConfiguration.bandCount)
            #expect(preset.gains.allSatisfy { EqualizerConfiguration.gainRange.contains($0) })
            #expect(EqualizerConfiguration.preampRange.contains(preset.preamp))
        }
        #expect(Set(EqualizerPreset.all.map(\.id)).count == EqualizerPreset.all.count)
        #expect(EqualizerPreset.all.first?.id == EqualizerPreset.flat.id)
    }

    @Test func selectingAPresetEnablesItAndPersists() {
        let suite = "equalizer.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }

        let settings = EqualizerSettings(defaults: defaults)
        #expect(!settings.configuration.enabled)
        #expect(settings.selectedPresetID == EqualizerPreset.flat.id)
        #expect(settings.activePresetName == "关闭")

        let rock = EqualizerPreset.all.first { $0.id == "rock" }!
        settings.select(rock)
        #expect(settings.configuration.enabled)
        #expect(settings.configuration.gains == rock.gains)
        #expect(settings.configuration.preamp == rock.preamp)
        #expect(settings.selectedPresetID == "rock")
        #expect(settings.activePresetName == "摇滚")

        let reloaded = EqualizerSettings(defaults: defaults)
        #expect(reloaded.configuration == settings.configuration)
        #expect(reloaded.selectedPresetID == "rock")
    }

    @Test func editingABandMakesTheCurveCustomAndResetReturnsToFlat() {
        let suite = "equalizer.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }

        let settings = EqualizerSettings(defaults: defaults)
        settings.setGain(5, band: 3)
        #expect(settings.configuration.gains[3] == 5)
        #expect(settings.selectedPresetID == EqualizerSettings.customPresetID)
        #expect(settings.configuration.enabled == false)

        settings.setPreamp(-2)
        #expect(settings.configuration.preamp == -2)
        #expect(settings.selectedPresetID == EqualizerSettings.customPresetID)

        let reloaded = EqualizerSettings(defaults: defaults)
        #expect(reloaded.configuration.gains[3] == 5)
        #expect(reloaded.configuration.preamp == -2)
        #expect(reloaded.selectedPresetID == EqualizerSettings.customPresetID)

        settings.reset()
        #expect(settings.configuration.gains.allSatisfy { $0 == 0 })
        #expect(settings.configuration.preamp == 0)
        #expect(settings.selectedPresetID == EqualizerPreset.flat.id)
    }
}
