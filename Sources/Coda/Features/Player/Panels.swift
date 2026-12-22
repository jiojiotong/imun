import SwiftUI

// MARK: - Lyrics panel

struct LyricsPanel: View {
    @EnvironmentObject private var player: PlayerService
    @ObservedObject private var lyricsCursor = PlayerService.shared.lyricsCursor
    @EnvironmentObject private var settings: SettingsManager

    @State private var activeIndex: Int?
    @State private var isUserScrolling = false

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider().opacity(0.3)
            content
        }
        #if os(tvOS)
        .frame(width: 520)
        #else
        .frame(width: 320)
        #endif
        .frame(maxHeight: .infinity)
        .blocksTouchPassThrough(in: RoundedRectangle(cornerRadius: Theme.Radius.panel, style: .continuous))
        .compatGlass(interactive: true, in: RoundedRectangle(cornerRadius: Theme.Radius.panel, style: .continuous))
        .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.panel, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.panel, style: .continuous)
                .strokeBorder(.primary.opacity(0.06), lineWidth: 0.5)
        )
        #if os(tvOS)
        // Menu closes the panel before leaving the page;
        // Play/Pause works while focus is inside it.
        .onExitCommand { player.activePanel = nil }
        .onPlayPauseCommand { player.togglePlayPause() }
        #endif
    }

    private var header: some View {
        HStack {
            VStack(alignment: .leading, spacing: Theme.Spacing.micro) {
                Text("歌词")
                    .font(Theme.Typography.cardTitle)
                if let contributor = player.lyrics?.contributor {
                    Text("贡献者：\(contributor)")
                        .font(Theme.Typography.caption)
                        .foregroundStyle(.tertiary)
                }
            }
            Spacer()
            Button {
                player.activePanel = nil
            } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.secondary)
                    .frame(width: 22, height: 22)
                    .background(.primary.opacity(0.06), in: Circle())
                    .frame(width: 44, height: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.pressable)
            .tvFocusLift()
            .accessibilityLabel("关闭歌词面板")
        }
        .padding(.horizontal, Theme.Spacing.component)
        .padding(.vertical, Theme.Spacing.component)
    }

    @ViewBuilder
    private var content: some View {
        if let lyrics = player.lyrics, !lyrics.isEmpty {
            ScrollViewReader { proxy in
                ScrollView(showsIndicators: false) {
                    LazyVStack(alignment: .leading, spacing: Theme.Spacing.component) {
                        Color.clear.frame(height: 120)
                        ForEach(lyrics.lines) { line in
                            lyricLine(line, isActive: lyricsCursor.activeIndices.contains(line.id))
                                .id(line.id)
                        }
                        Color.clear.frame(height: 160)
                    }
                    .padding(.horizontal, Theme.Spacing.page)
                }
                .onChange(of: lyricsCursor.activeIndex) { index in
                    guard index != activeIndex else { return }
                    activeIndex = index
                    guard !isUserScrolling, let index else { return }
                    withAnimation(.spring(response: 0.7, dampingFraction: 0.85)) {
                        proxy.scrollTo(index, anchor: .center)
                    }
                }
                .onAppear {
                    adoptCursor(proxy: proxy)
                }
                .onChange(of: player.currentTrack?.id) { _ in
                    activeIndex = nil
                    proxy.scrollTo(0, anchor: .top)
                }
                .lyricsScrollTracking(isUserScrolling: $isUserScrolling) {
                    guard let index = lyricsCursor.activeIndex else { return }
                    activeIndex = index
                    withAnimation(.spring(response: 0.7, dampingFraction: 0.85)) {
                        proxy.scrollTo(index, anchor: .center)
                    }
                }
            }
        } else if player.lyrics?.isInstrumental == true {
            EmptyStateView(icon: "music.quarternote.3", title: "纯音乐", subtitle: "请欣赏")
        } else if player.lyrics != nil {
            // Loaded but empty: not a load in progress.
            EmptyStateView(icon: "quote.bubble", title: "暂无歌词")
        } else if player.lyricsLoadFailed {
            EmptyStateView(icon: "quote.bubble", title: "歌词加载失败",
                           subtitle: "切换歌词来源或稍后重试")
        } else if player.hasCurrentTrack {
            VStack(spacing: Theme.Spacing.control) {
                ProgressView().controlSize(.small)
                Text("歌词加载中…")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            EmptyStateView(icon: "quote.bubble", title: "暂无歌词")
        }
    }


    /// Jump straight to the line the song is on. Used when the view appears,
    /// where waiting for the next line change would leave the lyrics parked at
    /// the top. Scrolling is deferred a turn: the list has not laid out yet
    /// while `onAppear` runs, and `scrollTo` on an unlaid list does nothing.
    private func adoptCursor(proxy: ScrollViewProxy) {
        let index = lyricsCursor.activeIndex
        activeIndex = index
        guard let index else { return }
        DispatchQueue.main.async {
            proxy.scrollTo(index, anchor: .center)
        }
    }

    private func lyricLine(_ line: LyricLine, isActive: Bool) -> some View {
        Button {
            player.seek(to: line.time - player.lyricsTimeOffset)
        } label: {
            VStack(alignment: .leading, spacing: Theme.Spacing.tight) {
                if settings.lyricsAnnotation == .romaji, let romaji = line.romaji {
                    Text(romaji)
                        .font(.system(size: isActive ? 12 : 11))
                        .foregroundStyle(isActive ? AnyShapeStyle(.secondary) : AnyShapeStyle(.tertiary))
                }
                LyricText(
                    line: line,
                    size: isActive ? 16 : 14,
                    weight: isActive ? .bold : .medium,
                    // Core Text needs a resolved colour, so the hierarchical
                    // styles the other rows use are spelled out here.
                    color: isActive ? .primary : .secondary
                )
                if settings.showLyricsTranslation, let translation = line.translation {
                    Text(translation)
                        .font(.system(size: isActive ? 13 : 12))
                        .foregroundStyle(isActive ? AnyShapeStyle(.secondary) : AnyShapeStyle(.tertiary))
                }
            }
            .multilineTextAlignment(.leading)
            .frame(maxWidth: .infinity, alignment: .leading)
            .contentShape(Rectangle())
            .opacity(isActive ? 1 : 0.75)
            .blur(radius: isActive || isUserScrolling ? 0 : 0.3)
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .animation(.spring(response: 0.4, dampingFraction: 0.8), value: isActive)
        .animation(.easeOut(duration: 0.25), value: isUserScrolling)
    }
}

// MARK: - Queue panel

struct QueuePanel: View {
    @EnvironmentObject private var player: PlayerService

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider().opacity(0.3)
            if let current = player.currentTrack {
                ScrollView(showsIndicators: false) {
                    LazyVStack(alignment: .leading, spacing: Theme.Spacing.micro) {
                        PlaybackHandoffList()
                            .padding(.bottom, Theme.Spacing.small)
                        sectionLabel("正在播放")
                        QueueRow(track: current, isCurrent: true)

                        if !player.upcomingTracks.isEmpty {
                            sectionLabel("即将播放")
                                .padding(.top, Theme.Spacing.control)
                            ForEach(Array(player.upcomingTracks.prefix(100).enumerated())
                                        .map { (index: $0.offset, track: $0.element,
                                                key: "\($0.offset)-\($0.element.id)") },
                                    id: \.key) { row in
                                QueueRow(track: row.track, isCurrent: false,
                                         upcomingIndex: row.index)
                            }
                            if player.upcomingTrackCount > 100 {
                                // The panel caps rows; say so instead of
                                // looking like the queue ends at 100.
                                Text("显示前 100 首，共 \(player.upcomingTrackCount) 首待播")
                                    .font(Theme.Typography.caption)
                                    .foregroundStyle(.tertiary)
                                    .padding(.horizontal, Theme.Spacing.small)
                                    .padding(.top, Theme.Spacing.tight)
                            }
                        }
                    }
                    .padding(Theme.Spacing.control)
                }
            } else {
                ScrollView(showsIndicators: false) {
                    VStack(spacing: Theme.Spacing.control) {
                        PlaybackHandoffList()
                        EmptyStateView(icon: "list.bullet", title: "播放队列是空的",
                                       subtitle: "播放一些音乐吧")
                    }
                    .padding(Theme.Spacing.control)
                }
            }
        }
        #if os(tvOS)
        .frame(width: 560)
        #else
        .frame(width: 340)
        #endif
        .frame(maxHeight: .infinity)
        .background(.regularMaterial)
        .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.panel, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.panel, style: .continuous)
                .strokeBorder(.primary.opacity(0.06), lineWidth: 0.5)
        )
        #if os(tvOS)
        .onExitCommand { player.activePanel = nil }
        .onPlayPauseCommand { player.togglePlayPause() }
        #endif
    }

    private var header: some View {
        HStack {
            Text("播放队列")
                .font(Theme.Typography.cardTitle)
            Text("\(player.queueDisplayTotal) 首")
                .font(Theme.Typography.caption)
                .foregroundStyle(.tertiary)
            Spacer()
            Button {
                player.activePanel = nil
            } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.secondary)
                    .frame(width: 22, height: 22)
                    .background(.primary.opacity(0.06), in: Circle())
                    .frame(width: 44, height: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.pressable)
            .tvFocusLift()
            .accessibilityLabel("关闭播放队列")
        }
        .padding(.horizontal, Theme.Spacing.component)
        .padding(.vertical, Theme.Spacing.component)
    }

    private func sectionLabel(_ text: LocalizedStringKey) -> some View {
        Text(text)
            .font(Theme.Typography.caption.weight(.semibold))
            .foregroundStyle(.tertiary)
            .padding(.horizontal, Theme.Spacing.small)
            .padding(.vertical, Theme.Spacing.tight)
    }
}

private struct QueueRow: View {
    let track: Track
    let isCurrent: Bool
    var upcomingIndex: Int? = nil

    @EnvironmentObject private var player: PlayerService
    @State private var isHovering = false

    /// Hover reveals remove on pointer platforms; tvOS has no
    /// hover, so the explicit stop is always present there.
    private var showsRemoveButton: Bool {
        #if os(tvOS)
        return true
        #else
        return isHovering
        #endif
    }

    var body: some View {
        HStack(spacing: Theme.Spacing.small) {
            Button {
                guard !isCurrent else { return }
                if let upcomingIndex { player.jumpToUpcoming(at: upcomingIndex, matching: track.id) }
                else { player.jumpTo(track) }
            } label: {
                HStack(spacing: Theme.Spacing.control) {
                    CachedAsyncImage(url: track.album.picUrl?.resizedImageURL(96), animated: false)
                        .frame(width: 36, height: 36)
                        .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                    VStack(alignment: .leading, spacing: Theme.Spacing.micro) {
                        Text(track.name)
                            .font(Theme.Typography.caption.weight(isCurrent ? .bold : .medium))
                            .foregroundStyle(.primary)
                            .lineLimit(1)
                        Text(track.artistNames)
                            .font(Theme.Typography.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                    Spacer(minLength: 0)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            .disabled(isCurrent)
            .accessibilityLabel(isCurrent ? "正在播放：\(track.name)，\(track.artistNames)" : "\(track.name)，\(track.artistNames)")
            .accessibilityHint(isCurrent ? "" : "跳到这首歌")

            #if os(macOS)
            TrackDownloadButton(track: track, isVisible: isHovering)
            #endif

            ZStack {
                if isCurrent {
                    PlayingIndicator(animating: player.isPlaying)
                } else if showsRemoveButton {
                    Button {
                        if let upcomingIndex { player.removeUpcoming(at: upcomingIndex, matching: track.id) }
                        else { player.removeFromUpcoming(track) }
                    } label: {
                        Image(systemName: "xmark")
                            .font(.system(size: 9, weight: .semibold))
                            .foregroundStyle(.tertiary)
                            .frame(width: 32, height: 32)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.pressable)
                    .tvFocusLift()
                    .accessibilityLabel("移除")
                    #if !os(tvOS)
                    .help("移除")
                    #endif
                } else {
                    Text(Formatters.duration(track.duration))
                        .font(Theme.Typography.caption.monospacedDigit())
                        .foregroundStyle(.quaternary)
                }
            }
            .frame(width: 32)
        }
        .padding(.horizontal, Theme.Spacing.small)
        .padding(.vertical, Theme.Spacing.tight)
        .background(.primary.opacity(isHovering ? 0.06 : 0), in: RoundedRectangle(cornerRadius: Theme.Radius.standard))
        .contentShape(Rectangle())
        #if !os(tvOS)
        .onHover { isHovering = $0 }
        .contextMenu {
            if !isCurrent {
                Button(role: .destructive) {
                    if let upcomingIndex { player.removeUpcoming(at: upcomingIndex, matching: track.id) }
                    else { player.removeFromUpcoming(track) }
                } label: {
                    Label("从待播清单移除", systemImage: "minus.circle")
                }
            }
        }
        #endif
    }
}
