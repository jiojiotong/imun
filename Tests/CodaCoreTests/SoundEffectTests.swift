import Foundation
import Testing
@testable import CodaCore

@Suite("Sound effect tests")
@MainActor
struct SoundEffectTests {
    @Test func everyPresetIsValidAndOffIsTransparent() {
        for preset in SoundEffectPreset.all {
            #expect(preset.profile.toneGains.count == EqualizerConfiguration.bandCount)
            #expect(preset.profile.toneGains.allSatisfy { EqualizerConfiguration.gainRange.contains($0) })
            #expect(EqualizerConfiguration.preampRange.contains(preset.profile.tonePreamp))
            #expect((0...100).contains(preset.profile.reverbWetDryMix))
            #expect((0...100).contains(preset.profile.delayWetDryMix))
            #expect((0...2).contains(preset.profile.delayTime))
        }
        let off = SoundEffectPreset.off.profile
        #expect(off.reverb == .none)
        #expect(off.reverbWetDryMix == 0)
        #expect(off.delayWetDryMix == 0)
        #expect(off.toneGains.allSatisfy { $0 == 0 })
        #expect(Set(SoundEffectPreset.all.map(\.id)).count == SoundEffectPreset.all.count)
        #expect(SoundEffectPreset.preset(withID: "airpods4")?.category == .device)
        #expect(SoundEffectPreset.preset(withID: "burmester")?.name == "柏林之声")
    }

    @Test func intensityIsClampedAndOffIsNotActive() {
        #expect(SoundEffectConfiguration(presetID: "missing").presetID == SoundEffectPreset.offID)
        #expect(SoundEffectConfiguration(presetID: "surround", intensity: -3).intensity == 0)
        #expect(SoundEffectConfiguration(presetID: "surround", intensity: 9).intensity == 1)
        #expect(!SoundEffectConfiguration(presetID: SoundEffectPreset.offID, intensity: 1).isEnabled)
        #expect(!SoundEffectConfiguration(presetID: "surround", intensity: 0).isEnabled)
        #expect(SoundEffectConfiguration(presetID: "surround", intensity: 0.7).isEnabled)
    }

    @Test func selectingAnEffectPersistsAndResetReturnsToOff() {
        let suite = "sound-effect.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }

        let settings = SoundEffectSettings(defaults: defaults)
        #expect(settings.configuration.presetID == SoundEffectPreset.offID)
        #expect(!settings.isActive)
        #expect(settings.activePresetName == "关闭")

        let surround = SoundEffectPreset.all.first { $0.id == "surround" }!
        settings.select(surround)
        #expect(settings.isActive)
        #expect(settings.configuration.intensity == 1)
        #expect(settings.activePresetName == "3D环绕")

        settings.setIntensity(0.55)
        let reloaded = SoundEffectSettings(defaults: defaults)
        #expect(reloaded.configuration == settings.configuration)
        #expect(reloaded.configuration.intensity == 0.55)

        settings.setIntensity(0)
        #expect(!settings.isActive)
        settings.select(surround)
        #expect(settings.configuration.intensity == 1)

        settings.reset()
        #expect(settings.configuration.presetID == SoundEffectPreset.offID)
        #expect(settings.configuration.intensity == 1)
        #expect(!settings.isActive)
    }
}
