import SwiftUI

struct SleepTimerMenu: View {
    @ObservedObject private var player: PlayerService
    @ObservedObject private var sleepTimer: SleepTimer

    init(player: PlayerService) {
        _player = ObservedObject(wrappedValue: player)
        _sleepTimer = ObservedObject(wrappedValue: player.sleepTimer)
    }

    var body: some View {
        Menu {
            if let activeStatus {
                Label(activeStatus, systemImage: "timer")
                    .disabled(true)
                Divider()
            }

            ForEach([15, 30, 45, 60, 90], id: \.self) { minutes in
                Button(String(localized: "\(minutes) 分钟")) {
                    sleepTimer.schedule(afterMinutes: minutes)
                }
                .disabled(!player.hasCurrentTrack)
            }

            Button {
                sleepTimer.scheduleAtEndOfCurrentTrack(trackID: player.currentTrack?.id)
            } label: {
                Label("当前歌曲结束时停止", systemImage: "music.note")
            }
            .disabled(!player.hasCurrentTrack)

            if sleepTimer.state.isActive {
                Divider()
                Button("取消睡眠定时") {
                    sleepTimer.cancel()
                }
            }
        } label: {
            // The remaining time is derived from the deadline, so
            // without a tick the label froze at the value from
            // when it last rendered ("剩余 29:59" for half an
            // hour). Only the label ticks: rebuilding the whole
            // menu every second can dismiss it while open.
            if case .countdown = sleepTimer.state {
                TimelineView(.periodic(from: .now, by: 1)) { _ in
                    Label(menuTitle, systemImage: "timer.circle.fill")
                }
            } else {
                Label(menuTitle, systemImage: sleepTimer.state.isActive ? "timer.circle.fill" : "timer")
            }
        }
        .disabled(!player.hasCurrentTrack && !sleepTimer.state.isActive)
    }

    private var menuTitle: String {
        switch sleepTimer.state {
        case .inactive:
            return String(localized: "睡眠定时")
        case .countdown:
            return String.localizedStringWithFormat(
                String(localized: "睡眠定时（剩余 %@）"),
                remainingDuration
            )
        case .endOfCurrentTrack:
            return String(localized: "睡眠定时（本曲结束）")
        }
    }

    private var activeStatus: String? {
        switch sleepTimer.state {
        case .inactive:
            return nil
        case .countdown:
            return String.localizedStringWithFormat(
                String(localized: "剩余 %@"),
                remainingDuration
            )
        case .endOfCurrentTrack:
            return String(localized: "将在当前歌曲结束时停止")
        }
    }

    private var remainingDuration: String {
        guard case .countdown(let deadline) = sleepTimer.state else { return "" }
        return Formatters.duration(max(0, deadline.timeIntervalSinceNow))
    }
}

/// The sleep-timer sheet: an Apple Clock-style hour/minute wheel picker
/// (DatePicker wheel), not the old fixed 15/30/45/60/90 list.
/// The picked date's hour/minute components are the duration;
/// "开始" is disabled at 0h 0m so schedule(afterMinutes:)'s
/// precondition(minutes > 0) can never fire from the UI.
struct SleepTimerWheelSheet: View {
    @ObservedObject private var player: PlayerService
    @ObservedObject private var sleepTimer: SleepTimer
    @Environment(\.dismiss) private var dismiss
    @State private var selectedDate: Date =
        Calendar.current.date(bySettingHour: 0, minute: 30, second: 0, of: Date()) ?? Date()

    init(player: PlayerService) {
        _player = ObservedObject(wrappedValue: player)
        _sleepTimer = ObservedObject(wrappedValue: player.sleepTimer)
    }

    private var totalMinutes: Int {
        let components = Calendar.current.dateComponents([.hour, .minute], from: selectedDate)
        return (components.hour ?? 0) * 60 + (components.minute ?? 0)
    }

    private var activeStatus: String? {
        switch sleepTimer.state {
        case .inactive:
            return nil
        case .countdown(let deadline):
            return String.localizedStringWithFormat(
                String(localized: "剩余 %@"),
                Formatters.duration(max(0, deadline.timeIntervalSinceNow))
            )
        case .endOfCurrentTrack:
            return String(localized: "将在当前歌曲结束时停止")
        }
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 24) {
                if case .countdown = sleepTimer.state {
                    TimelineView(.periodic(from: .now, by: 1)) { _ in
                        if let activeStatus {
                            Text(activeStatus)
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                        }
                    }
                } else if let activeStatus {
                    Text(activeStatus)
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                }
                #if os(tvOS)
                // No DatePicker on tvOS: preset durations, one press each.
                ForEach([15, 30, 45, 60, 90], id: \.self) { minutes in
                    Button(String(localized: "\(minutes) 分钟")) {
                        sleepTimer.schedule(afterMinutes: minutes)
                        dismiss()
                    }
                    .frame(minWidth: 320, minHeight: 64)
                    .disabled(!player.hasCurrentTrack)
                }
                #else
                DatePicker("睡眠定时", selection: $selectedDate, displayedComponents: [.hourAndMinute])
                    .datePickerStyle(.wheel)
                    .labelsHidden()
                    .accessibilityLabel("睡眠定时长")
                Button("开始") {
                    sleepTimer.schedule(afterMinutes: totalMinutes)
                    dismiss()
                }
                .buttonStyle(.borderedProminent).tint(Theme.accentDeep)
                .frame(minWidth: 120, minHeight: 44)
                .disabled(totalMinutes == 0 || !player.hasCurrentTrack)
                #endif
                Button {
                    sleepTimer.scheduleAtEndOfCurrentTrack(trackID: player.currentTrack?.id)
                    dismiss()
                } label: {
                    Label("当前歌曲结束时停止", systemImage: "music.note")
                }
                .frame(minHeight: 44)
                .disabled(!player.hasCurrentTrack)
                if sleepTimer.state.isActive {
                    Button("取消睡眠定时") {
                        sleepTimer.cancel()
                        dismiss()
                    }
                }
            }
            .padding()
            .navigationTitle("睡眠定时")
            #if !os(tvOS)
            .navigationBarTitleDisplayMode(.inline)
            #endif
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("取消") { dismiss() }
                }
            }
        }
        .presentationDetents([.medium])
    }
}

/// The transport row's sleep-timer button (iOS). Lives in the shuffle slot;
/// the loop modes live on the single three-state loop button (§2.3).
/// Holds its own @ObservedObject on sleepTimer so the icon follows state
/// (reading player.sleepTimer.state through the environment object alone
/// would not re-render on change).
struct SleepTimerTransportButton: View {
    @ObservedObject private var player: PlayerService
    @ObservedObject private var sleepTimer: SleepTimer
    var size: CGFloat = 17
    var width: CGFloat
    var height: CGFloat = 64
    @State private var showsSheet = false

    init(player: PlayerService, size: CGFloat = 17, width: CGFloat, height: CGFloat = 64) {
        _player = ObservedObject(wrappedValue: player)
        _sleepTimer = ObservedObject(wrappedValue: player.sleepTimer)
        self.size = size
        self.width = width
        self.height = height
    }

    var body: some View {
        PlayerTransportButton(icon: sleepTimer.state.isActive ? "timer.circle.fill" : "timer",
                              label: "睡眠定时", size: size, width: width, height: height,
                              active: sleepTimer.state.isActive, isToggle: true) {
            showsSheet = true
        }
        .sheet(isPresented: $showsSheet) {
            #if os(tvOS)
            SleepTimerWheelSheet(player: player).preferredColorScheme(.light)
            #else
            SleepTimerWheelSheet(player: player)
            #endif
        }
    }
}
