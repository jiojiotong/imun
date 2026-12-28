#if os(iOS) || os(tvOS)
import SwiftUI
import UIKit

/// Ten-band graphic equalizer panel, shared by the combined audio-effects
/// sheet. The sheet supplies the navigation bar, tabs and reset button.
struct EqualizerPanel: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject private var equalizer = EqualizerSettings.shared
    @State private var showsSavePreset = false
    @State private var saveBasePreset: EqualizerPreset?
    @State private var renameTarget: EqualizerPreset?
    @State private var deleteTarget: EqualizerPreset?

    var body: some View {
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
        .sheet(isPresented: $showsSavePreset) {
            EqualizerPresetNameSheet(title: "保存均衡器预设", initialName: "") { name in
                let saved: Bool
                if let saveBasePreset {
                    saved = equalizer.saveCustomPreset(named: name, basedOn: saveBasePreset)
                } else {
                    saved = equalizer.saveCustomPreset(named: name)
                }
                // Keep the base preset (and the sheet) on failure so
                // the name can be fixed and retried against the same
                // curve instead of silently saving the loaded one.
                if saved { saveBasePreset = nil }
                return saved
            }
        }
        .sheet(item: $renameTarget) { preset in
            EqualizerPresetNameSheet(title: "重命名预设", initialName: preset.name) { name in
                equalizer.renameCustomPreset(id: preset.id, to: name)
            }
        }
        .alert("删除均衡器预设？", isPresented: Binding(
            get: { deleteTarget != nil },
            set: { if !$0 { deleteTarget = nil } })) {
            Button("删除", role: .destructive) {
                if let target = deleteTarget { equalizer.deletePreset(id: target.id) }
                deleteTarget = nil
            }
            Button("取消", role: .cancel) { deleteTarget = nil }
        } message: {
            Text(deleteTarget?.name ?? "")
        }
    }

    private var cardBackground: some View {
        RoundedRectangle(cornerRadius: 16, style: .continuous)
            .fill(Theme.Mono.surface(colorScheme))
    }

    private var enableBinding: Binding<Bool> {
        Binding(get: { equalizer.configuration.enabled },
                set: { equalizer.setEnabled($0) })
    }

    private var enableCard: some View {
        HStack(spacing: 12) {
            Image(systemName: "slider.vertical.3")
                .font(.headline)
                .foregroundStyle(Theme.accent)
                .frame(width: 34, height: 34)
                .background(RoundedRectangle(cornerRadius: 9, style: .continuous)
                    .fill(Theme.accent.opacity(0.14)))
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
            HStack {
                Text("预设")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                if !equalizer.hiddenBuiltInPresetIDs.isEmpty {
                    Button("恢复内置预设") { equalizer.restoreAllBuiltInPresets() }
                        .font(.caption.weight(.semibold))
                }
                Button("保存为预设") { saveBasePreset = nil; showsSavePreset = true }
                    .font(.caption.weight(.semibold))
                    .disabled(!equalizer.canSaveCustomPreset)
            }
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    ForEach(equalizer.allPresets) { preset in
                        HStack(spacing: 4) {
                        presetChip(title: preset.name,
                                   selected: equalizer.selectedPresetID == preset.id) {
                            equalizer.select(preset)
                        }
                        #if !os(tvOS)
                        .contextMenu {
                            if equalizer.isCustomPreset(preset) {
                                Button("用当前曲线覆盖") {
                                    equalizer.overwriteCustomPreset(id: preset.id)
                                }
                                Button("重命名") { renameTarget = preset }
                            } else {
                                Button("以此为基础保存") { saveBasePreset = preset; showsSavePreset = true }
                                    .disabled(!equalizer.canSaveCustomPreset)
                            }
                            Button("删除", role: .destructive) { deleteTarget = preset }
                        }
                        #endif
                        #if os(tvOS)
                        // Explicit menu instead of long-press.
                        Menu {
                            presetActions(preset)
                        } label: {
                            Image(systemName: "ellipsis")
                                .frame(width: 44, height: 44)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .tvFocusLift()
                        .accessibilityLabel("预设操作：\(preset.name)")
                        #endif
                        }
                    }
                    if equalizer.selectedPresetID == EqualizerSettings.customPresetID {
                        // Status, not an action: a focusable chip here
                        // is a dead stop in the tvOS focus walk.
                        presetChip(title: "未保存自定义", selected: true, focusable: false) {}
                    }
                }
                .padding(.vertical, 2)
            }
            Text(equalizer.canSaveCustomPreset
                 ? "修改自定义预设后会自动保存；内置预设不会被改写。"
                 : "自定义预设已达上限（\(EqualizerSettings.maximumCustomPresets) 个），删除后可继续保存。")
                .font(.caption2)
                .foregroundStyle(.secondary)
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(cardBackground)
    }

    @ViewBuilder
    private func presetActions(_ preset: EqualizerPreset) -> some View {
        if equalizer.isCustomPreset(preset) {
            Button("用当前曲线覆盖") {
                equalizer.overwriteCustomPreset(id: preset.id)
            }
            Button("重命名") { renameTarget = preset }
        } else {
            Button("以此为基础保存") { saveBasePreset = preset; showsSavePreset = true }
                .disabled(!equalizer.canSaveCustomPreset)
        }
        Button("删除", role: .destructive) { deleteTarget = preset }
    }

    private func presetChip(title: String, selected: Bool, focusable: Bool = true,
                            action: @escaping () -> Void) -> some View {
        Group {
            if focusable {
                Button(action: action) { presetChipLabel(title: title, selected: selected) }
                    .buttonStyle(.plain)
                    .tvFocusLift()
                    .accessibilityAddTraits(selected ? .isSelected : [])
            } else {
                // Plain label: not a button, so the focus engine
                // walks straight past it.
                presetChipLabel(title: title, selected: selected)
                    .accessibilityAddTraits(selected ? .isSelected : [])
            }
        }
    }

    private func presetChipLabel(title: String, selected: Bool) -> some View {
        Text(title)
            .font(.subheadline.weight(selected ? .semibold : .regular))
            .padding(.horizontal, 14)
            .padding(.vertical, 8)
            .frame(minHeight: 44)
            .contentShape(Rectangle())
            .background(Capsule().fill(selected ? Theme.accentDeep : Theme.Mono.fill(colorScheme)))
            .foregroundStyle(selected ? Color.white : Color.primary)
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
            #if os(tvOS)
            // Chevron steppers add two rows the iPad height clipped;
            // the taller band labels below need the extra room.
            .frame(height: 268)
            #else
            .frame(height: 200)
            #endif
            .opacity(equalizer.configuration.enabled ? 1 : 0.55)
        }
        .padding(.vertical, 14)
        .padding(.horizontal, 8)
        .frame(maxWidth: .infinity)
        .background(cardBackground)
    }

    private func bandBinding(_ index: Int) -> Binding<Float> {
        Binding(get: { equalizer.configuration.gains.indices.contains(index) ? equalizer.configuration.gains[index] : 0 },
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
            #if os(tvOS)
            TVStepControl(
                value: Binding(get: { Double(equalizer.configuration.preamp) },
                               set: { equalizer.setPreamp(Float($0)) }),
                range: Double(EqualizerConfiguration.preampRange.lowerBound)...Double(EqualizerConfiguration.preampRange.upperBound),
                step: 1,
                accessibilityLabelText: String(localized: "前置增益"),
                valueText: preampText)
            #else
            Slider(
                value: Binding(get: { Double(equalizer.configuration.preamp) },
                               set: { equalizer.setPreamp(Float($0)) }),
                in: Double(EqualizerConfiguration.preampRange.lowerBound)...Double(EqualizerConfiguration.preampRange.upperBound),
                step: 1)
                .accessibilityLabel("前置增益")
                .accessibilityValue(preampText)
            #endif
            Text("提升低频或高频较多时，适当降低前置增益可避免破音。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(cardBackground)
    }

    private var preampText: String {
        let value = Int(min(24, max(-24, equalizer.configuration.preamp.isFinite ? equalizer.configuration.preamp : 0)))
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

    /// Track height: shorter on tvOS where the chevron steppers take
    /// the vertical space above and below.
    private var sliderHeight: CGFloat {
        #if os(tvOS)
        104
        #else
        160
        #endif
    }

    /// Gain/frequency labels: 10pt is a phone size; across a room
    /// the band values were unreadable on tvOS.
    private var labelFontSize: CGFloat {
        #if os(tvOS)
        16
        #else
        10
        #endif
    }

    var body: some View {
        VStack(spacing: 6) {
            Text(gainText)
                .font(.system(size: labelFontSize, weight: .medium).monospacedDigit())
                .foregroundStyle(isActive ? Color.primary : Color.secondary)
                .frame(height: labelFontSize + 4)
            #if os(tvOS)
            bandButton(systemImage: "chevron.up", label: "增大") {
                gain = min(range.upperBound, gain + 1)
            }
            #endif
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
                        .fill(isActive ? Theme.accent : Color.secondary.opacity(0.35))
                        .frame(width: 5, height: fillHeight)
                        .position(x: width / 2, y: height - fillHeight / 2)
                    Rectangle()
                        .fill(Color.secondary.opacity(0.28))
                        .frame(width: 16, height: 1)
                        .position(x: width / 2, y: height / 2)
                    Circle()
                        .fill(isActive ? Color.white : Color(uiColor: .systemGray))
                        .frame(width: 20, height: 20)
                        .overlay(Circle().stroke(isActive ? Theme.accent : Color.secondary.opacity(0.6), lineWidth: 2))
                        .shadow(color: .black.opacity(isActive ? 0.18 : 0), radius: 3, y: 1)
                        .position(x: width / 2, y: knobY)
                }
                .frame(width: width, height: height)
                .contentShape(Rectangle())
                #if !os(tvOS)
                // tvOS adjusts with the chevron steppers; a remote
                // touch-surface drag here fought focus movement.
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
                #endif
            }
            .frame(height: sliderHeight)
            #if os(tvOS)
            bandButton(systemImage: "chevron.down", label: "减小") {
                gain = max(range.lowerBound, gain - 1)
            }
            #endif
            Text(frequencyLabel)
                .font(.system(size: labelFontSize, weight: .medium))
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
        }
        #if !os(tvOS)
        .accessibilityElement(children: .ignore)
        #endif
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

    #if os(tvOS)
    private func bandButton(systemImage: String, label: String,
                            action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: systemImage)
                .font(.system(size: 17, weight: .semibold))
                .frame(width: 52, height: 36)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityLabel("\(frequencyLabel)赫兹\(label)")
    }
    #endif

    private var gainText: String {
        let value = Int(min(24, max(-24, gain.isFinite ? gain : 0)))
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

private struct EqualizerPresetNameSheet: View {
    let title: String
    let initialName: String
    /// Returns whether the name was accepted; the sheet stays up
    /// with the typed name intact when it was not.
    let onSave: (String) -> Bool
    @Environment(\.dismiss) private var dismiss
    @State private var name: String
    @State private var saveFailed = false

    init(title: String, initialName: String, onSave: @escaping (String) -> Bool) {
        self.title = title
        self.initialName = initialName
        self.onSave = onSave
        _name = State(initialValue: initialName)
    }

    var body: some View {
        NavigationStack {
            Form {
                Section("预设名称") {
                    TextField("例如：AirPods 夜间人声", text: $name)
                        .textInputAutocapitalization(.never)
                        .onChange(of: name) { _ in saveFailed = false }
                    if saveFailed {
                        Text("保存失败：名称不可用或自定义预设已达上限。")
                            .font(.caption.weight(.semibold))
                    }
                }
            }
            .navigationTitle(title)
            #if !os(tvOS)
            .navigationBarTitleDisplayMode(.inline)
            #endif
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("取消") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("保存") {
                        if onSave(name) { dismiss() } else { saveFailed = true }
                    }
                    .disabled(name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
        }
        .presentationDetents([.medium])
        // Presented from the player's dark audio sheet; do not fall
        // back to the system scheme for the nested presentation.
        #if os(tvOS)
        .preferredColorScheme(.light)
        #else
        .preferredColorScheme(.dark)
        #endif
    }
}
#endif
