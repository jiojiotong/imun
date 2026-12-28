import SwiftUI

enum AudioEffectsTab: String, CaseIterable, Identifiable {
    case effects
    case equalizer

    var id: String { rawValue }

    var title: String {
        switch self {
        case .effects: return "音效"
        case .equalizer: return "均衡器"
        }
    }
}

#if os(iOS) || os(tvOS)
import AVFoundation
import UIKit

/// Combined sound-effects and ten-band equalizer sheet, opened from the
/// player controls.
struct AudioEffectsView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject private var equalizer = EqualizerSettings.shared
    @State private var routeOutputs: [AirPods4Route.Output] = []

    private var isAirPods4ANC: Bool {
        AirPods4Route.isAirPods4(outputs: routeOutputs)
    }

    /// Whether this tab already carries the recommended curve, so
    /// the card can say so instead of offering 应用 forever.
    private var recommendationApplied: Bool {
        switch tab {
        case .equalizer:
            return equalizer.configuration.enabled
                && equalizer.selectedPresetID == EqualizerPreset.airpods4.id
                && equalizer.configuration.gains == EqualizerPreset.airpods4.gains
                && equalizer.configuration.preamp == EqualizerPreset.airpods4.preamp
        case .effects:
            return soundEffects.configuration.presetID == SoundEffectPreset.airpods4.id
                && soundEffects.configuration.isEnabled
        }
    }
    @ObservedObject private var soundEffects = SoundEffectSettings.shared
    @Environment(\.dismiss) private var dismiss
    @State private var tab: AudioEffectsTab
    #if os(tvOS)
    @FocusState private var tabPickerFocused: Bool
    #endif

    init(initialTab: AudioEffectsTab = .effects) {
        _tab = State(initialValue: initialTab)
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                Picker("音效与均衡器", selection: $tab) {
                    ForEach(AudioEffectsTab.allCases) { item in
                        Text(item.title).tag(item)
                    }
                }
                .pickerStyle(.segmented)
                #if os(tvOS)
                .focused($tabPickerFocused)
                #endif
                .padding(.horizontal, 16)
                .padding(.top, 10)
                .padding(.bottom, 2)

                if isAirPods4ANC {
                    airPods4Recommendation
                        .padding(.horizontal, 16)
                        .padding(.top, 10)
                }

                Group {
                    switch tab {
                    case .effects:
                        SoundEffectPanel()
                    case .equalizer:
                        EqualizerPanel()
                    }
                }
            }
            .background(Theme.Mono.background(colorScheme).ignoresSafeArea())
            .navigationTitle(tab.title)
            #if !os(tvOS)
            .navigationBarTitleDisplayMode(.inline)
            #endif
            .toolbar {
                // Each branch must be a complete ToolbarItem: splitting
                // the opening brace across #if/#else is a parse error.
                #if os(tvOS)
                ToolbarItem(placement: .automatic) {
                    Button("重置") { resetCurrentTab() }
                        .disabled(!canResetCurrentTab)
                }
                #else
                ToolbarItem(placement: .navigationBarLeading) {
                    Button("重置") { resetCurrentTab() }
                        .disabled(!canResetCurrentTab)
                }
                #endif
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                }
            }
        }
        #if os(tvOS)
        // Deterministic entry point: land on the tab picker, down
        // walks into the panel. Without this the sheet's first focus
        // was wherever the engine guessed (toolbar or a preset chip).
        .defaultFocus($tabPickerFocused, true)
        #endif
        // The player is always dark; nil here followed the system
        // scheme and presented a light sheet over it on tvOS/iOS
        // light mode.
        #if os(tvOS)
        .preferredColorScheme(.light)
        #else
        .preferredColorScheme(.dark)
        #endif
        .onAppear(perform: updateRoute)
        .onReceive(NotificationCenter.default.publisher(for: AVAudioSession.routeChangeNotification)
            .receive(on: RunLoop.main)) { _ in
            updateRoute()
        }
    }

    private func updateRoute() {
        routeOutputs = AVAudioSession.sharedInstance().currentRoute.outputs.map { port in
            AirPods4Route.Output(
                name: port.portName,
                isBluetooth: [.bluetoothA2DP, .bluetoothLE, .bluetoothHFP].contains(port.portType))
        }
    }

    private var airPods4Recommendation: some View {
        HStack(spacing: 10) {
            Image(systemName: "airpods")
                .font(.headline)
                .foregroundStyle(Theme.accent)
                .frame(width: 30, height: 30)
                .background(Circle().fill(Theme.accent.opacity(0.14)))
            VStack(alignment: .leading, spacing: 2) {
                Text("检测到 AirPods 4")
                    .font(.subheadline.weight(.semibold))
                Text("开放式降噪调音建议：低频补偿，柔和高频")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Button(recommendationApplied ? "已应用" : "应用") {
                if tab == .equalizer {
                    EqualizerSettings.shared.select(.airpods4)
                } else {
                    SoundEffectSettings.shared.select(.airpods4)
                }
            }
            .font(.caption.weight(.semibold))
            .frame(minWidth: 44, minHeight: 44)
            .contentShape(Rectangle())
            .disabled(recommendationApplied)
        }
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 14, style: .continuous)
            .fill(Theme.accent.opacity(0.10)))
    }

    private var canResetCurrentTab: Bool {
        switch tab {
        case .effects:
            return soundEffects.configuration.presetID != SoundEffectPreset.offID
                || abs(soundEffects.configuration.intensity - 1) > 0.001
        case .equalizer:
            return equalizer.configuration.enabled
                || equalizer.selectedPresetID != EqualizerPreset.flat.id
                || equalizer.configuration.gains.contains { $0 != 0 }
                || equalizer.configuration.preamp != 0
        }
    }

    private func resetCurrentTab() {
        switch tab {
        case .effects:
            soundEffects.reset()
        case .equalizer:
            equalizer.reset()
        }
    }
}

/// Sound effect preset grid with an intensity control.
struct SoundEffectPanel: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject private var soundEffects = SoundEffectSettings.shared

    #if os(tvOS)
    // Full-screen sheet on a TV: two columns made each card
    // ~800pt wide. Three columns keep cards scannable by focus.
    private let columns = [
        GridItem(.flexible(), spacing: 20),
        GridItem(.flexible(), spacing: 20),
        GridItem(.flexible(), spacing: 20)
    ]
    #else
    private let columns = [
        GridItem(.flexible(), spacing: 12),
        GridItem(.flexible(), spacing: 12)
    ]
    #endif

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                headerCard
                ForEach(SoundEffectCategory.allCases) { category in
                    let presets = SoundEffectPreset.presets(in: category)
                    if !presets.isEmpty {
                        VStack(alignment: .leading, spacing: 10) {
                            Text(category.title)
                                .font(.subheadline.weight(.semibold))
                                .foregroundStyle(.secondary)
                                .padding(.horizontal, 4)
                            LazyVGrid(columns: columns, spacing: 12) {
                                ForEach(presets) { preset in
                                    effectCard(preset)
                                }
                            }
                        }
                    }
                }
                intensityCard
                Text("音效通过混响、延时与独立音色曲线实时处理播放，不会修改原始音频文件。可与均衡器同时使用。品牌调音为风格化预设，不代表官方合作或授权。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 4)
                    .padding(.bottom, 6)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
        }
    }

    private var cardBackground: some View {
        RoundedRectangle(cornerRadius: 16, style: .continuous)
            .fill(Theme.Mono.surface(colorScheme))
    }

    private var headerCard: some View {
        HStack(spacing: 12) {
            Image(systemName: soundEffects.configuration.isEnabled
                ? soundEffects.configuration.preset.icon : "waveform")
                .font(.headline)
                .foregroundStyle(Theme.accent)
                .frame(width: 34, height: 34)
                .background(RoundedRectangle(cornerRadius: 9, style: .continuous)
                    .fill(Theme.accent.opacity(0.14)))
            VStack(alignment: .leading, spacing: 2) {
                Text(soundEffects.configuration.isEnabled
                    ? "当前音效：\(soundEffects.configuration.preset.name)" : "未启用音效")
                    .font(.headline)
                Text(soundEffects.configuration.isEnabled
                    ? "实时作用于正在播放的歌曲" : "选择下方任意音效即可开启")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Spacer()
        }
        .padding(14)
        .background(cardBackground)
    }

    private func effectCard(_ preset: SoundEffectPreset) -> some View {
        let selected = soundEffects.configuration.presetID == preset.id
        return Button {
            soundEffects.select(preset)
        } label: {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Image(systemName: preset.icon)
                        .font(.system(size: 15, weight: .semibold))
                        .foregroundStyle(selected ? Color.white : Theme.accent)
                        .frame(width: 32, height: 32)
                        .background(Circle().fill(selected ? Theme.accentDeep : Theme.accent.opacity(0.14)))
                    Spacer()
                    if selected {
                        Image(systemName: "checkmark.circle.fill")
                            .font(.system(size: 18, weight: .semibold))
                            .foregroundStyle(Theme.accent)
                    }
                }
                Text(preset.name)
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.primary)
                Text(preset.subtitle)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                    .multilineTextAlignment(.leading)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .padding(12)
            .frame(maxWidth: .infinity, minHeight: 116, alignment: .topLeading)
            .background(RoundedRectangle(cornerRadius: 16, style: .continuous)
                .fill(selected ? Theme.accent.opacity(0.10) : Theme.Mono.surface(colorScheme)))
            .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(selected ? Theme.accent : Color.clear, lineWidth: 1.5))
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityAddTraits(selected ? .isSelected : [])
        .accessibilityLabel("\(preset.name)，\(preset.subtitle)")
    }

    private var intensityCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("效果强度")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                Text(intensityText)
                    .font(.subheadline.monospacedDigit())
            }
            #if os(tvOS)
            TVStepControl(
                value: Binding(get: { Double(soundEffects.configuration.intensity) },
                               set: { soundEffects.setIntensity(Float($0)) }),
                range: 0...1,
                step: 0.05,
                accessibilityLabelText: String(localized: "音效强度"),
                valueText: intensityText)
            .disabled(soundEffects.configuration.presetID == SoundEffectPreset.offID)
            #else
            Slider(
                value: Binding(get: { Double(soundEffects.configuration.intensity) },
                               set: { soundEffects.setIntensity(Float($0)) }),
                in: 0...1,
                step: 0.05)
                .disabled(soundEffects.configuration.presetID == SoundEffectPreset.offID)
                .accessibilityLabel("音效强度")
                .accessibilityValue(intensityText)
            #endif
            Text("调节混响、延时与音色处理的整体强度，0% 等同于关闭。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(cardBackground)
        .opacity(soundEffects.configuration.presetID == SoundEffectPreset.offID ? 0.55 : 1)
    }

    private var intensityText: String {
        let value = soundEffects.configuration.intensity
        let percent = value.isFinite ? Int((min(1, max(0, value)) * 100).rounded()) : 0
        return "\(percent)%"
    }
}
#endif
