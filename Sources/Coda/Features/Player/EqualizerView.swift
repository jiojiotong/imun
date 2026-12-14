#if os(iOS)
import SwiftUI
import UIKit

/// Ten-band graphic equalizer, opened as a sheet from Settings.
struct EqualizerView: View {
    @ObservedObject private var equalizer = EqualizerSettings.shared
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    enableCard
                    presetCard
                    bandCard
                    preampCard
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
            }
            .background(Color(uiColor: .systemGroupedBackground).ignoresSafeArea())
            .navigationTitle("均衡器")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .navigationBarLeading) {
                    Button("重置") { equalizer.reset() }
                        .disabled(equalizer.selectedPresetID == EqualizerPreset.flat.id
                            && equalizer.configuration.gains.allSatisfy { $0 == 0 }
                            && equalizer.configuration.preamp == 0)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                }
            }
        }
        .preferredColorScheme(nil)
    }

    private var cardBackground: some View {
        RoundedRectangle(cornerRadius: 16, style: .continuous)
            .fill(Color(uiColor: .secondarySystemGroupedBackground))
    }

    private var enableBinding: Binding<Bool> {
        Binding(get: { equalizer.configuration.enabled },
                set: { equalizer.setEnabled($0) })
    }

    private var enableCard: some View {
        HStack(spacing: 12) {
            Image(systemName: "slider.vertical.3")
                .font(.headline)
                .foregroundStyle(Color.accentColor)
                .frame(width: 34, height: 34)
                .background(RoundedRectangle(cornerRadius: 9, style: .continuous)
                    .fill(Color.accentColor.opacity(0.14)))
            VStack(alignment: .leading, spacing: 2) {
                Text("启用均衡器")
                    .font(.headline)
                Text(equalizer.configuration.enabled ? "实时作用于正在播放的歌曲" : "关闭时保持原始音质")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Toggle("", isOn: enableBinding)
                .labelsHidden()
                .accessibilityLabel("启用均衡器")
        }
        .padding(14)
        .background(cardBackground)
    }

    private var presetCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("预设")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(.secondary)
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    ForEach(EqualizerPreset.all) { preset in
                        presetChip(title: preset.name,
                                   selected: equalizer.selectedPresetID == preset.id) {
                            equalizer.select(preset)
                        }
                    }
                    if equalizer.selectedPresetID == EqualizerSettings.customPresetID {
                        presetChip(title: "自定义", selected: true) {}
                    }
                }
                .padding(.vertical, 2)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(cardBackground)
    }

    private func presetChip(title: String, selected: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(title)
                .font(.subheadline.weight(selected ? .semibold : .regular))
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
                .background(Capsule().fill(selected ? Color.accentColor : Color(uiColor: .tertiarySystemFill)))
                .foregroundStyle(selected ? Color.white : Color.primary)
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    private var bandCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("频段")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                Text("±12 dB")
                    .font(.caption)
                    .foregroundStyle(.tertiary)
            }
            HStack(spacing: 0) {
                ForEach(Array(EqualizerConfiguration.frequencies.enumerated()), id: \.offset) { index, frequency in
                    EqualizerBandSlider(frequency: frequency,
                                        gain: bandBinding(index),
                                        isActive: equalizer.configuration.enabled)
                        .frame(maxWidth: .infinity)
                }
            }
            .frame(height: 200)
            .opacity(equalizer.configuration.enabled ? 1 : 0.55)
        }
        .padding(.vertical, 14)
        .padding(.horizontal, 8)
        .frame(maxWidth: .infinity)
        .background(cardBackground)
    }

    private func bandBinding(_ index: Int) -> Binding<Float> {
        Binding(get: { equalizer.configuration.gains[index] },
                set: { equalizer.setGain($0, band: index) })
    }

    private var preampCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("前置增益")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                Text(preampText)
                    .font(.subheadline.monospacedDigit())
            }
            Slider(
                value: Binding(get: { Double(equalizer.configuration.preamp) },
                               set: { equalizer.setPreamp(Float($0)) }),
                in: Double(EqualizerConfiguration.preampRange.lowerBound)...Double(EqualizerConfiguration.preampRange.upperBound),
                step: 1)
                .accessibilityLabel("前置增益")
                .accessibilityValue(preampText)
            Text("提升低频或高频较多时，适当降低前置增益可避免破音。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(cardBackground)
    }

    private var preampText: String {
        let value = Int(equalizer.configuration.preamp)
        if value > 0 { return "+\(value) dB" }
        return "\(value) dB"
    }
}

/// Vertical gain slider for one frequency band. Drag across the track to set
/// the gain in whole decibels.
private struct EqualizerBandSlider: View {
    let frequency: Float
    @Binding var gain: Float
    let isActive: Bool

    private let range = EqualizerConfiguration.gainRange

    var body: some View {
        VStack(spacing: 6) {
            Text(gainText)
                .font(.system(size: 10, weight: .medium).monospacedDigit())
                .foregroundStyle(isActive ? Color.primary : Color.secondary)
                .frame(height: 14)
            GeometryReader { geometry in
                let width = max(geometry.size.width, 1)
                let height = max(geometry.size.height, 1)
                let progress = CGFloat((gain - range.lowerBound) / (range.upperBound - range.lowerBound))
                let fillHeight = max(2, height * progress)
                let knobY = min(max(height * (1 - progress), 11), height - 11)
                ZStack {
                    Capsule()
                        .fill(Color.secondary.opacity(0.16))
                        .frame(width: 5, height: height)
                        .position(x: width / 2, y: height / 2)
                    Capsule()
                        .fill(isActive ? Color.accentColor : Color.secondary.opacity(0.35))
                        .frame(width: 5, height: fillHeight)
                        .position(x: width / 2, y: height - fillHeight / 2)
                    Rectangle()
                        .fill(Color.secondary.opacity(0.28))
                        .frame(width: 16, height: 1)
                        .position(x: width / 2, y: height / 2)
                    Circle()
                        .fill(isActive ? Color.white : Color(uiColor: .systemGray))
                        .frame(width: 20, height: 20)
                        .overlay(Circle().stroke(isActive ? Color.accentColor : Color.secondary.opacity(0.6), lineWidth: 2))
                        .shadow(color: .black.opacity(isActive ? 0.18 : 0), radius: 3, y: 1)
                        .position(x: width / 2, y: knobY)
                }
                .frame(width: width, height: height)
                .contentShape(Rectangle())
                .gesture(
                    DragGesture(minimumDistance: 0)
                        .onChanged { value in
                            let clampedY = min(max(value.location.y, 0), height)
                            let fraction = 1 - clampedY / height
                            let raw = range.lowerBound + Float(fraction) * (range.upperBound - range.lowerBound)
                            let next = min(max(raw.rounded(), range.lowerBound), range.upperBound)
                            if next != gain { gain = next }
                        }
                )
            }
            .frame(height: 160)
            Text(frequencyLabel)
                .font(.system(size: 10, weight: .medium))
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(Text("\(frequencyLabel)赫兹"))
        .accessibilityValue(Text(gainText))
        .accessibilityAdjustableAction { direction in
            switch direction {
            case .increment:
                gain = min(range.upperBound, gain + 1)
            case .decrement:
                gain = max(range.lowerBound, gain - 1)
            @unknown default:
                break
            }
        }
    }

    private var gainText: String {
        let value = Int(gain)
        if value > 0 { return "+\(value)" }
        return "\(value)"
    }

    private var frequencyLabel: String {
        if frequency >= 1000 {
            let thousands = frequency / 1000
            if thousands == thousands.rounded() { return "\(Int(thousands))k" }
            return String(format: "%.1fk", Double(thousands))
        }
        return "\(Int(frequency))"
    }
}
#endif
