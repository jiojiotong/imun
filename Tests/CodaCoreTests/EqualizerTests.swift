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

    @Test func customPresetsCanBeSavedRenamedAndDeleted() {
        let suite = "equalizer.custom.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }

        let settings = EqualizerSettings(defaults: defaults)
        settings.setEnabled(true)
        settings.setGain(4, band: 6)
        settings.saveCustomPreset(named: "AirPods 夜间人声")
        #expect(settings.customPresets.count == 1)
        let saved = settings.customPresets[0]
        #expect(saved.name == "AirPods 夜间人声")
        #expect(settings.selectedPresetID == saved.id)
        #expect(settings.activePresetName == "AirPods 夜间人声")

        settings.renameCustomPreset(id: saved.id, to: "AirPods 人声夜听")
        #expect(settings.customPresets.first?.name == "AirPods 人声夜听")
        settings.setGain(6, band: 6)
        #expect(settings.customPresets.first?.gains[6] == 6)

        let reloaded = EqualizerSettings(defaults: defaults)
        #expect(reloaded.customPresets.first?.name == "AirPods 人声夜听")
        #expect(reloaded.customPresets.first?.gains[6] == 6)
        reloaded.deleteCustomPreset(id: saved.id)
        #expect(reloaded.customPresets.isEmpty)
    }

    @Test func builtInPresetsCanBeDeletedAndRestored() {
        let suite = "equalizer.builtins.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }

        let settings = EqualizerSettings(defaults: defaults)
        settings.selectPreset(id: "rock")
        settings.deletePreset(id: "rock")
        #expect(!settings.allPresets.contains { $0.id == "rock" })
        #expect(settings.selectedPresetID == EqualizerPreset.flat.id)

        let reloaded = EqualizerSettings(defaults: defaults)
        #expect(!reloaded.allPresets.contains { $0.id == "rock" })
        reloaded.restoreBuiltInPreset(id: "rock")
        #expect(reloaded.allPresets.contains { $0.id == "rock" })

        reloaded.deletePreset(id: EqualizerPreset.flat.id)
        reloaded.deletePreset(id: EqualizerPreset.airpods4.id)
        #expect(!reloaded.allPresets.contains { $0.id == EqualizerPreset.flat.id })
        reloaded.restoreAllBuiltInPresets()
        #expect(reloaded.allPresets.contains { $0.id == EqualizerPreset.flat.id })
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

    @Test func selectingHiddenBuiltInRestoresItAndSaveBasedOnUsesThatCurve() {
        let suite = "equalizer.hidden.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }
        let settings = EqualizerSettings(defaults: defaults)
        settings.deletePreset(id: EqualizerPreset.airpods4.id)
        #expect(!settings.allPresets.contains { $0.id == EqualizerPreset.airpods4.id })
        // The AirPods recommendation selects it directly.
        settings.select(.airpods4)
        #expect(settings.allPresets.contains { $0.id == EqualizerPreset.airpods4.id })
        #expect(EqualizerSettings(defaults: defaults).selectedPresetID == EqualizerPreset.airpods4.id)
        // "以此为基础保存" on rock while airpods4 is loaded saves rock.
        #expect(settings.saveCustomPreset(named: "摇滚副本", basedOn: .rock))
        #expect(settings.customPresets.first?.gains == EqualizerPreset.rock.gains)
        #expect(settings.customPresets.first?.preamp == EqualizerPreset.rock.preamp)
    }

    @Test func resetDisablesAndDuplicateCustomIDsLoadOnce() throws {
        let suite = "equalizer.reset.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }
        let dup = EqualizerPreset(id: "custom.dup", name: "重复", gains: [1,0,0,0,0,0,0,0,0,0], preamp: 0)
        defaults.set(try JSONEncoder().encode([dup, dup]), forKey: "equalizer.customPresets")
        defaults.set(["rock", "bogus"], forKey: "equalizer.hiddenBuiltInPresets")
        let settings = EqualizerSettings(defaults: defaults)
        #expect(settings.customPresets.count == 1)
        #expect(settings.hiddenBuiltInPresetIDs == ["rock"])
        settings.select(EqualizerPreset.rock)
        #expect(settings.configuration.enabled)
        settings.reset()
        #expect(!settings.configuration.enabled)
        #expect(settings.activePresetName == "关闭")
    }

    @Test func failedSaveBasedOnLeavesSoundAndSelectionUntouched() {
        let suite = "equalizer.failedsave.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }
        let settings = EqualizerSettings(defaults: defaults)
        settings.select(.jazz)
        let before = settings.configuration
        // Blank name: rejected, and the base curve must not load.
        #expect(!settings.saveCustomPreset(named: "   ", basedOn: .rock))
        #expect(settings.configuration == before)
        #expect(settings.selectedPresetID == EqualizerPreset.jazz.id)
        #expect(settings.customPresets.isEmpty)
        // A good name still loads and saves the base curve.
        #expect(settings.saveCustomPreset(named: "摇滚副本", basedOn: .rock))
        #expect(settings.configuration.gains == EqualizerPreset.rock.gains)
        #expect(settings.configuration.enabled)
    }

    @Test func airPods4RouteNeedsALoneBluetoothAirPods4() {
        func out(_ name: String, _ bt: Bool = true) -> AirPods4Route.Output {
            .init(name: name, isBluetooth: bt)
        }
        #expect(AirPods4Route.isAirPods4(outputs: [out("AirPods 4")]))
        #expect(AirPods4Route.isAirPods4(outputs: [out("小明的AirPods 4")]))
        #expect(AirPods4Route.isAirPods4(outputs: [out("AirPods4降噪")]))
        // Renamed non-Bluetooth sink, multi-output route, and
        // lookalike names must not trigger the recommendation.
        #expect(!AirPods4Route.isAirPods4(outputs: [out("AirPods 4 客厅", false)]))
        #expect(!AirPods4Route.isAirPods4(outputs: [out("AirPods 4"), out("HomePod", false)]))
        #expect(!AirPods4Route.isAirPods4(outputs: [out("AirPods 40")]))
        #expect(!AirPods4Route.isAirPods4(outputs: [out("AirPods Pro")]))
        #expect(!AirPods4Route.isAirPods4(outputs: [out("MyAirPods 4")]))
        #expect(!AirPods4Route.isAirPods4(outputs: []))
    }

    @Test func selectingFlatTurnsTheEqualizerOff() {
        let suite = "equalizer.flat.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }
        let settings = EqualizerSettings(defaults: defaults)
        settings.select(.rock)
        #expect(settings.configuration.enabled)
        settings.select(.flat)
        #expect(!settings.configuration.enabled)
        #expect(settings.activePresetName == "关闭")
        #expect(settings.selectedPresetID == EqualizerPreset.flat.id)
    }
}
