import Combine
import Foundation
import MediaPlayer

/// System Now Playing integration: media keys, Control Center, lock-screen metadata.
@MainActor
final class NowPlayingManager {
    static let shared = NowPlayingManager()

    private weak var player: PlayerService?
    private var artworkTask: Task<Void, Never>?
    private var playbackStateCancellables: Set<AnyCancellable> = []
    private var info: [String: Any] = [:]
    /// Identity of the published metadata, not just the track id:
    /// the same id can arrive as a different song (another platform's
    /// copy, a re-tagged upload), and keying on the id alone kept
    /// the previous song's cover on the lock screen.
    private var metadataIdentity: String?
    private var likeInFlight = false

    private init() {}

    func attach(to player: PlayerService) {
        self.player = player
        playbackStateCancellables.removeAll()
        let center = MPRemoteCommandCenter.shared()
        // addTarget stacks: a second attach (player rebuilt) left
        // every remote command firing twice -- next skipped two
        // songs, toggle cancelled itself out.
        for command in [center.playCommand, center.pauseCommand,
                        center.togglePlayPauseCommand, center.nextTrackCommand,
                        center.previousTrackCommand,
                        center.changePlaybackPositionCommand,
                        center.changeShuffleModeCommand,
                        center.changeRepeatModeCommand, center.likeCommand] {
            command.removeTarget(nil)
        }
        // Explicitly off, not merely unregistered: a command left
        // enabled by an earlier build/session replaces prev/next
        // with ±15s on the lock screen (see note below).
        for command in [center.skipForwardCommand, center.skipBackwardCommand,
                        center.dislikeCommand, center.ratingCommand,
                        center.bookmarkCommand, center.changePlaybackRateCommand] {
            command.removeTarget(nil)
            command.isEnabled = false
        }

        // Explicit intent, not toggle: during an interruption or a
        // foreground load `isPlaying` does not reflect the intent,
        // so conditioning a toggle on it inverted play/pause.
        center.playCommand.addTarget { [weak player] _ in
            guard let player, player.hasCurrentTrack else { return .noActionableNowPlayingItem }
            player.setPlaybackIntent(true)
            return .success
        }
        center.pauseCommand.addTarget { [weak player] _ in
            guard let player, player.hasCurrentTrack else { return .noActionableNowPlayingItem }
            player.setPlaybackIntent(false)
            return .success
        }
        center.togglePlayPauseCommand.addTarget { [weak player] _ in
            guard let player, player.hasCurrentTrack else { return .noActionableNowPlayingItem }
            player.togglePlayPause()
            return .success
        }
        center.nextTrackCommand.addTarget { [weak player] _ in
            guard let player, player.hasCurrentTrack else { return .noActionableNowPlayingItem }
            player.next()
            return .success
        }
        center.previousTrackCommand.addTarget { [weak player] _ in
            guard let player, player.hasCurrentTrack else { return .noActionableNowPlayingItem }
            // FM has no previous song: reporting success for a dead
            // button left the lock screen pretending it worked.
            guard !player.isFMMode else { return .commandFailed }
            player.previous()
            return .success
        }
        center.changePlaybackPositionCommand.addTarget { [weak player] event in
            guard let player, player.hasCurrentTrack,
                  let event = event as? MPChangePlaybackPositionCommandEvent else { return .commandFailed }
            player.seek(to: event.positionTime)
            return .success
        }
        // Explicitly enabled: a command left disabled by a previous
        // session/state shows dead buttons on the lock screen.
        for command in [center.playCommand, center.pauseCommand,
                        center.togglePlayPauseCommand, center.nextTrackCommand,
                        center.previousTrackCommand,
                        center.changePlaybackPositionCommand,
                        center.changeShuffleModeCommand,
                        center.changeRepeatModeCommand] {
            command.isEnabled = true
        }

        // Like feedback (Control Center long-press / CarPlay; isActive = hearted)
        center.likeCommand.isEnabled = true
        center.likeCommand.localizedTitle = String(localized: "喜欢")
        center.likeCommand.localizedShortTitle = String(localized: "喜欢")
        center.likeCommand.addTarget { [weak player] _ in
            guard let track = player?.currentTrack else { return .noActionableNowPlayingItem }
            // A double-tap raced two toggles and cancelled itself
            // out while the heart showed the first one's result.
            guard !NowPlayingManager.shared.likeInFlight else { return .success }
            NowPlayingManager.shared.likeInFlight = true
            Task { @MainActor in
                await AccountStore.shared.toggleLike(trackID: track.id)
                NowPlayingManager.shared.likeInFlight = false
                NowPlayingManager.shared.refreshLikeState()
            }
            return .success
        }

        // NB: we deliberately do NOT register skipForward/skipBackward (±15s).
        // Enabling those commands makes iOS show "back 15s / forward 15s" on the
        // lock screen and Dynamic Island *instead of* previous/next track — a
        // podcast-style layout that's wrong for a music player and hid the
        // skip-track buttons (#83, #87). Previous/next above stay the system
        // media buttons everywhere, including CarPlay.

        // Shuffle / Repeat — backs the shuffle and repeat buttons on the CarPlay Now Playing screen.
        center.changeShuffleModeCommand.addTarget { [weak player] event in
            guard let player,
                  let event = event as? MPChangeShuffleModeCommandEvent else { return .commandFailed }
            let wantOn = event.shuffleType != .off
            if player.isFMMode {
                // FM has no shuffle; put the system switch back where the
                // player actually is instead of leaving it showing on.
                center.changeShuffleModeCommand.currentShuffleType =
                    player.shuffleEnabled ? .items : .off
                return .success
            }
            if player.shuffleEnabled != wantOn { player.toggleShuffle() }
            return .success
        }
        center.changeRepeatModeCommand.addTarget { [weak player] event in
            guard let player,
                  let event = event as? MPChangeRepeatModeCommandEvent else { return .commandFailed }
            // MPRepeatType: .off / .one / .all → RepeatMode: .off / .one / .all
            let target: RepeatMode? = switch event.repeatType {
                case .off:  .off
                case .one:  .one
                case .all:  .all
                default:    nil
            }
            if player.isFMMode {
                // Setting repeatMode directly would bypass the FM guard in
                // cycleRepeatMode and leak into the next queue after FM.
                center.changeRepeatModeCommand.currentRepeatType = switch player.repeatMode {
                case .off: .off
                case .one: .one
                case .all: .all
                }
                return .success
            }
            if let target, player.repeatMode != target { player.setRepeatMode(target) }
            return .success
        }

        #if os(macOS)
        // Shuffle is one of the queue orders on macOS (`shuffleEnabled` is
        // derived), so observe the order and map it back to on/off.
        player.$queueOrder
            .map { $0 == .shuffled }
            .removeDuplicates()
            .sink { enabled in
                center.changeShuffleModeCommand.currentShuffleType = enabled ? .items : .off
            }
            .store(in: &playbackStateCancellables)
        #else
        player.$shuffleEnabled
            .removeDuplicates()
            .sink { enabled in
                center.changeShuffleModeCommand.currentShuffleType = enabled ? .items : .off
            }
            .store(in: &playbackStateCancellables)
        #endif

        player.$repeatMode
            .removeDuplicates()
            .sink { mode in
                center.changeRepeatModeCommand.currentRepeatType = switch mode {
                case .off: .off
                case .one: .one
                case .all: .all
                }
            }
            .store(in: &playbackStateCancellables)
    }

    /// Reflects the current track's hearted state on the like command.
    func refreshLikeState() {
        guard let track = player?.currentTrack else {
            MPRemoteCommandCenter.shared().likeCommand.isActive = false
            return
        }
        MPRemoteCommandCenter.shared().likeCommand.isActive =
            AccountStore.shared.isLiked(track.id)
    }

    func updateMetadata(for track: Track, duration: TimeInterval) {
        // A duration-only refresh for the same track (quality rollback,
        // measured duration) must not rewind the lock screen to 0 or claim
        // playback while paused; a new track starts from the player's own
        // position/state (restored sessions are paused at their progress,
        // resumed tracks start at resumeAt, not 0).
        // Length-prefixed fields: a bare "|" join collided when a
        // title/artist itself contained "|" (name "a|b"+artist "c"
        // vs name "a"+artist "b|c"), retaining the wrong artwork.
        let identity = [String(track.id), track.name, track.artistNames,
                        track.album.name, track.album.picUrl ?? ""]
            .map { "\($0.count):\($0)" }.joined(separator: "|")
        let sameTrack = metadataIdentity == identity
        // Not the preserved info value: republishing it would restart the
        // system's extrapolation from a stale position.
        // A bogus measured duration (0/NaN from a broken stream)
        // published verbatim left the lock screen with no scrubber
        // or a NaN elapsed the system extrapolates forever.
        let safeDuration = duration.isFinite && duration > 0 ? min(duration, 86_400) : 0
        let rawElapsed = player?.progress ?? 0
        // Unknown duration is not unbounded elapsed: a corrupt
        // 1e308 progress was published for the system to extrapolate.
        let elapsed = rawElapsed.isFinite
            ? min(max(rawElapsed, 0), safeDuration > 0 ? safeDuration : 86_400)
            : 0
        let rawRate = sameTrack
            ? (info[MPNowPlayingInfoPropertyPlaybackRate] as? Double ?? (player?.isPlaying == true ? 1.0 : 0.0))
            : (player?.isPlaying == true ? 1.0 : 0.0)
        // A new track publishes metadata while it is still
        // resolving: claiming rate 1 there let the system
        // extrapolate the lock-screen progress through the whole
        // resolve/load silence, then snap it back at first sound.
        let rate = NowPlayingRatePlan.effective(
            requested: rawRate, isPlaying: player?.isPlaying == true,
            showsPlaybackLoading: player?.showsPlaybackLoading == true)
        // Same track: keep the artwork already published instead of
        // dropping it and re-downloading on every duration refresh
        // (the lock screen flickered to a placeholder each time).
        let retainedArtwork = sameTrack ? info[MPMediaItemPropertyArtwork] : nil
        metadataIdentity = identity
        info = [
            MPMediaItemPropertyTitle: track.name,
            MPMediaItemPropertyArtist: track.artistNames,
            MPMediaItemPropertyAlbumTitle: track.album.name,
            MPMediaItemPropertyPlaybackDuration: safeDuration,
            MPNowPlayingInfoPropertyElapsedPlaybackTime: elapsed,
            MPNowPlayingInfoPropertyPlaybackRate: rate,
            // Declare the session as audio so system surfaces treat it as a
            // complete now-playing app (best-effort hardening for #36/#40).
            MPNowPlayingInfoPropertyMediaType: MPNowPlayingInfoMediaType.audio.rawValue,
            // Unknown duration (0) is missing metadata, not a live
            // stream: without this the lock screen dropped the
            // scrubber and showed a LIVE-style item.
            MPNowPlayingInfoPropertyIsLiveStream: false,
            MPNowPlayingInfoPropertyDefaultPlaybackRate: 1.0,
        ]
        if let retainedArtwork {
            info[MPMediaItemPropertyArtwork] = retainedArtwork
        }
        MPNowPlayingInfoCenter.default().nowPlayingInfo = info
        MPNowPlayingInfoCenter.default().playbackState = rate > 0 ? .playing : .paused
        refreshLikeState()

        if retainedArtwork != nil { return }
        artworkTask?.cancel()
        // 1024px: the lock screen's tap-to-fullscreen artwork presentation
        // needs high-resolution art to engage.
        guard let url = track.album.picUrl?.resizedImageURL(1024) else { return }
        let artworkIdentity = identity
        artworkTask = Task { [weak self] in
            let apply: ImageCache.CachedImageHandler = { [weak self] image in
                // Track check, not just cancellation: a cached-image
                // callback can already be queued when the next song
                // replaces the metadata, and must not paint the old
                // cover onto it.
                guard let self, !Task.isCancelled,
                      self.metadataIdentity == artworkIdentity,
                      image.size.width > 0, image.size.height > 0 else { return }
                let artwork = MPMediaItemArtwork(boundsSize: image.size) { _ in image }
                self.info[MPMediaItemPropertyArtwork] = artwork
                MPNowPlayingInfoCenter.default().nowPlayingInfo = self.info
            }
            if let image = await ImageCache.shared.image(for: url, priority: true, onCachedImage: apply) {
                apply(image)
            }
        }
    }

    func updateElapsed(_ elapsed: TimeInterval, rate: Double) {
        // No metadata published (cleared / never started): publishing
        // an elapsed-only dict resurrects a blank lock-screen item.
        guard metadataIdentity != nil, !info.isEmpty else { return }
        let duration = info[MPMediaItemPropertyPlaybackDuration] as? Double ?? 0
        let safeElapsed = elapsed.isFinite
            ? min(max(elapsed, 0), duration > 0 ? duration : 86_400) : 0
        // Same clamp as metadata: callers pass intent-based
        // rates (seek/toggle while buffering) that would run
        // the lock-screen clock over silence.
        let safeRate = NowPlayingRatePlan.effective(
            requested: rate, isPlaying: player?.isPlaying == true,
            showsPlaybackLoading: player?.showsPlaybackLoading == true)
        info[MPNowPlayingInfoPropertyElapsedPlaybackTime] = safeElapsed
        info[MPNowPlayingInfoPropertyPlaybackRate] = safeRate
        MPNowPlayingInfoCenter.default().nowPlayingInfo = info
        MPNowPlayingInfoCenter.default().playbackState = safeRate > 0 ? .playing : .paused
    }

    func clear() {
        artworkTask?.cancel()
        artworkTask = nil
        info = [:]
        metadataIdentity = nil
        MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
        MPNowPlayingInfoCenter.default().playbackState = .stopped
        MPRemoteCommandCenter.shared().likeCommand.isActive = false
    }
}
