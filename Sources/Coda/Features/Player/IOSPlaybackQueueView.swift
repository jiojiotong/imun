import SwiftUI

/// The iPad queue shares the player's backdrop and replaces its lyric column.
/// There is no navigation container, sheet chrome, or separate background.
struct IOSInlinePlaybackQueueView: View {
    @EnvironmentObject private var player: PlayerService
    @Environment(\.nowPlayingFlushPanelEdges) private var flushPanelEdges
    @State private var rows: [InlineQueueItem] = []

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.component) {
            HStack(alignment: .center, spacing: Theme.Spacing.small) {
                VStack(alignment: .leading, spacing: Theme.Spacing.tight) {
                    Text("待播清单")
                        .font(Theme.Typography.sectionTitle.weight(.bold))
                    Text(player.upcomingTrackCount > rows.count ? "\(player.upcomingTrackCount) 首歌曲 · 显示前 \(rows.count) 首" : "\(player.upcomingTrackCount) 首歌曲")
                        .font(Theme.Typography.secondary.weight(.medium))
                        .foregroundStyle(Theme.PlayerChrome.ink(0.55))
                }
                Spacer(minLength: 8)
            }
            .padding(.horizontal, flushPanelEdges ? 0 : Theme.Spacing.small)

            List {
                queueRows

                if rows.isEmpty {
                    Text(player.currentTrack == nil ? "播放队列是空的" : "没有待播歌曲")
                        .font(Theme.Typography.body)
                        .foregroundStyle(Theme.PlayerChrome.ink(0.55))
                        .frame(maxWidth: .infinity, minHeight: 140)
                        #if !os(tvOS)
                        .listRowSeparator(.hidden)
                        #endif
                        .listRowBackground(Color.clear)
                }
                PlaybackHandoffList()
                    #if !os(tvOS)
                    .listRowSeparator(.hidden)
                    #endif
                    .listRowBackground(Color.clear)
            }
            .listStyle(.plain)
            #if !os(tvOS)
            // scrollContentBackground is unavailable on tvOS.
            .scrollContentBackground(.hidden)
            #endif
            #if os(iOS) || os(tvOS)
            #if !os(tvOS)
            .environment(\.editMode, .constant(.active))
            #endif
            #endif
            .mask {
                LinearGradient(stops: [
                    .init(color: .clear, location: 0),
                    .init(color: .black, location: 0.025),
                    .init(color: .black, location: 0.91),
                    .init(color: .clear, location: 1)
                ], startPoint: .top, endPoint: .bottom)
            }
        }
        .foregroundStyle(Theme.PlayerChrome.ink())
        .padding(.horizontal, flushPanelEdges ? 0 : Theme.Layout.trackListInset)
        .padding(.top, flushPanelEdges ? 0 : Theme.Spacing.component)
        .accessibilityIdentifier("inlinePlaybackQueue")
        .onAppear { reconcile(player.upcomingTracks) }
        .onChange(of: player.upcomingTracks) { reconcile($0) }
    }

    @ViewBuilder
    private var queueRows: some View {
        #if os(tvOS)
        // No drag-reorder on tvOS (touch-surface drag fights focus);
        // each row's explicit menu moves/removes it instead.
        ForEach(Array(rows.enumerated()), id: \.element.id) { index, item in
            inlineRow(item.track, upcomingIndex: index)
                .listRowInsets(EdgeInsets(top: 10, leading: flushPanelEdges ? 0 : 8, bottom: 10, trailing: flushPanelEdges ? 0 : 8))
                // listRowSeparator is unavailable on tvOS.
                .listRowBackground(Color.clear)
        }
        #else
        ForEach(Array(rows.enumerated()), id: \.element.id) { index, item in
            inlineRow(item.track, upcomingIndex: index)
                .listRowInsets(EdgeInsets(top: 7, leading: flushPanelEdges ? 0 : 8, bottom: 7, trailing: flushPanelEdges ? 0 : 8))
                .listRowSeparator(.hidden)
                .listRowBackground(Color.clear)
        }
        .onMove { offsets, destination in
            if player.moveUpcoming(from: offsets, to: destination, matching: rows.map { $0.track.id }) {
                rows.move(fromOffsets: offsets, toOffset: destination)
            } else {
                reconcile(player.upcomingTracks)
            }
        }
        #endif
    }

    /// Keep a distinct identity per occurrence, including duplicate songs,
    /// so native drag reordering moves the same row throughout the gesture.
    private func reconcile(_ tracks: [Track]) {
        var available = Dictionary(grouping: rows, by: { $0.track.id })
        rows = tracks.map { track in
            if var matches = available[track.id], !matches.isEmpty {
                var item = matches.removeFirst()
                available[track.id] = matches
                item.track = track
                return item
            }
            return InlineQueueItem(track: track)
        }
    }

    private func inlineRow(_ track: Track, upcomingIndex: Int) -> some View {
        HStack(spacing: Theme.Spacing.small) {
        Button {
            player.jumpToUpcoming(at: upcomingIndex, matching: track.id)
        } label: {
            HStack(spacing: Theme.Spacing.control) {
                CachedAsyncImage(url: track.album.picUrl?.resizedImageURL(192), animated: false)
                    #if os(tvOS)
                    .frame(width: 64, height: 64)
                    #else
                    .frame(width: 48, height: 48)
                    #endif
                    .clipShape(RoundedRectangle(cornerRadius: 5, style: .continuous))
                VStack(alignment: .leading, spacing: Theme.Spacing.tight) {
                    Text(track.name)
                        .font(Theme.Typography.body.weight(.medium))
                        .foregroundStyle(Theme.PlayerChrome.ink(0.95))
                    Text(track.artistNames)
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(Theme.PlayerChrome.ink(0.55))
                }
                .lineLimit(1)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        #if !os(tvOS)
        .contextMenu {
            Button(role: .destructive) {
                player.removeUpcoming(at: upcomingIndex, matching: track.id)
            } label: {
                Label("从待播清单移除", systemImage: "minus.circle")
            }
        }
        #endif
        #if os(tvOS)
        // Explicit menu instead of long-press context menu.
        Menu {
            if upcomingIndex > 0 {
                Button("上移") { moveRow(at: upcomingIndex, to: upcomingIndex - 1) }
            }
            if upcomingIndex + 1 < rows.count {
                Button("下移") { moveRow(at: upcomingIndex, to: upcomingIndex + 2) }
            }
            Button(role: .destructive) {
                player.removeUpcoming(at: upcomingIndex, matching: track.id)
            } label: {
                Label("从待播清单移除", systemImage: "minus.circle")
            }
        } label: {
            Image(systemName: "ellipsis")
                .font(.system(size: 20, weight: .semibold))
                .frame(width: 52, height: 52)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityLabel("更多操作：\(track.name)")
        #endif
        }
        .accessibilityActions {
            if upcomingIndex > 0 {
                Button("上移") { moveRow(at: upcomingIndex, to: upcomingIndex - 1) }
            }
            if upcomingIndex + 1 < rows.count {
                Button("下移") { moveRow(at: upcomingIndex, to: upcomingIndex + 2) }
            }
        }
    }

    private func moveRow(at index: Int, to destination: Int) {
        let offsets = IndexSet(integer: index)
        if player.moveUpcoming(from: offsets, to: destination, matching: rows.map { $0.track.id }) {
            withAnimation(.easeInOut(duration: 0.2)) {
                rows.move(fromOffsets: offsets, toOffset: destination)
            }
        }
    }
}

private struct InlineQueueItem: Identifiable {
    let id = UUID()
    var track: Track
}
