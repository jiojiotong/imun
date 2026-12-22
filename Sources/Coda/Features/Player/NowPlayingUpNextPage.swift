#if os(iOS) || os(tvOS)
import SwiftUI

/// Full-screen preview of the song a swipe-up "next" would start. It mirrors
/// the portrait artwork page so the page revealed under the dragged player
/// reads as the upcoming song instead of a blank backdrop. Purely visual:
/// the real NowPlayingView replaces it once the swipe commits.
struct NowPlayingUpNextPage: View, Equatable {
    let track: Track
    let width: CGFloat
    let height: CGFloat

    private var artworkURL: URL? {
        track.album.picUrl?.resizedImageURL(1024)
    }

    private var controlsWidth: CGFloat {
        let contentWidth = max(0, min(width - 48, 960))
        return max(0, min(contentWidth - 16, 420))
    }

    private var controlScale: CGFloat {
        min(1.15, max(0.95, controlsWidth / 356))
    }

    private var controlsHeight: CGFloat {
        244 * controlScale
    }

    var body: some View {
        ZStack(alignment: .top) {
            background
            VStack(spacing: 0) {
                artwork
                metadata
                capsuleRow
                controls
            }
            .padding(.top, 34)
            .padding(.bottom, 8)
            .frame(width: width, height: height, alignment: .top)
        }
        .frame(width: width, height: height)
        .clipped()
    }

    private var background: some View {
        ZStack {
            Color.black
            CachedAsyncImage(url: artworkURL) { Color.black }
                .frame(width: width, height: height)
                .blur(radius: 48)
                .scaleEffect(1.2)
                // Rasterize the full-screen blur once; during the drag only
                // the offset changes and re-blurring every frame stalls it.
                .drawingGroup()
                .opacity(1.0)
            LinearGradient(colors: [Color.black.opacity(0.08), Color.black.opacity(0.62)],
                           startPoint: .top, endPoint: .bottom)
        }
        .frame(width: width, height: height)
        .clipped()
    }

    private var artwork: some View {
        // Mirror the real artwork page's inset card: same side
        // margins, corner radius and hairline border, same height,
        // so the revealed preview and the page it becomes line up.
        let cardShape = RoundedRectangle(cornerRadius: NowPlayingArtworkCardMetrics.cornerRadius,
                                         style: .continuous)
        return CachedAsyncImage(url: artworkURL) {
            ZStack {
                Color.white.opacity(0.06)
                Image(systemName: "music.note")
                    .font(.system(size: 72, weight: .light))
                    .foregroundStyle(.white.opacity(0.3))
            }
        }
        .frame(width: max(0, width - NowPlayingArtworkCardMetrics.horizontalMargin * 2))
        .frame(maxHeight: .infinity)
        .overlay(alignment: .bottom) {
            LinearGradient(colors: [.clear, Color.black.opacity(0.42)],
                           startPoint: .top, endPoint: .bottom)
                .frame(height: 110)
                .allowsHitTesting(false)
        }
        .clipShape(cardShape)
        .overlay {
            cardShape.strokeBorder(
                LinearGradient(
                    colors: [.white.opacity(NowPlayingArtworkCardMetrics.borderOpacity),
                             .white.opacity(0.03)],
                    startPoint: .top, endPoint: .bottom),
                lineWidth: NowPlayingArtworkCardMetrics.borderWidth)
        }
        .shadow(color: .black.opacity(0.18), radius: 36, y: 14)
    }

    private var metadata: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(track.name)
                .font(.system(size: 30, weight: .bold))
                .foregroundStyle(.white)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
            let artists = Array(track.artists.prefix(3))
            if !artists.isEmpty {
                HStack(spacing: 8) {
                    ForEach(artists) { artist in
                        Text(artist.name)
                            .font(.system(size: 15, weight: .medium))
                            .foregroundStyle(.white.opacity(0.9))
                            .lineLimit(1)
                            .minimumScaleFactor(0.65)
                            .frame(maxWidth: max(64, (controlsWidth - CGFloat(max(0, artists.count - 1)) * 8) / CGFloat(max(1, artists.count))))
                            .padding(.horizontal, 14)
                            .padding(.vertical, 7)
                            .background(Capsule().fill(.white.opacity(0.22)))
                            .overlay(Capsule().stroke(.white.opacity(0.3), lineWidth: 0.5))
                    }
                }
            }
        }
        .frame(width: controlsWidth, height: 90, alignment: .topLeading)
        .padding(.top, 20)
        .padding(.bottom, 12)
    }

    private var capsuleRow: some View {
        HStack(spacing: 8) {
            Image(systemName: "music.note")
                .font(.system(size: 13, weight: .semibold))
            Text(capsuleText)
                .font(.system(size: 15, weight: .medium))
                .lineLimit(1)
        }
        .foregroundStyle(.white.opacity(0.92))
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .background(Capsule().fill(.white.opacity(0.22)))
        .overlay(Capsule().stroke(.white.opacity(0.3), lineWidth: 0.5))
        .frame(width: controlsWidth, height: 40, alignment: .leading)
    }

    private var capsuleText: String {
        let album = track.album.name.trimmingCharacters(in: .whitespacesAndNewlines)
        return album.isEmpty ? "下一首" : album
    }

    private var controls: some View {
        VStack(spacing: 0) {
            VStack(spacing: 8) {
                ZStack(alignment: .leading) {
                    Capsule().fill(.white.opacity(0.22)).frame(height: 4)
                    Circle().fill(.white.opacity(0.85)).frame(width: 10, height: 10)
                }
                HStack {
                    Text("0:00")
                    Spacer()
                    Text(durationText)
                }
                .font(.system(size: 12).monospacedDigit())
                .foregroundStyle(.white.opacity(0.55))
            }
            .frame(height: 52 * controlScale)
            Spacer(minLength: 0)
            HStack(spacing: 0) {
                Image(systemName: "shuffle")
                    .font(.system(size: 18, weight: .medium))
                Spacer()
                Image(systemName: "backward.end.fill")
                    .font(.system(size: 28, weight: .medium))
                Spacer()
                ZStack {
                    Circle().fill(.white.opacity(0.95)).frame(width: 64, height: 64)
                    Image(systemName: "play.fill")
                        .font(.system(size: 24, weight: .bold))
                        .foregroundStyle(.black)
                        .offset(x: 2)
                }
                Spacer()
                Image(systemName: "forward.end.fill")
                    .font(.system(size: 28, weight: .medium))
                Spacer()
                Image(systemName: "list.bullet")
                    .font(.system(size: 18, weight: .medium))
            }
            .foregroundStyle(.white.opacity(0.9))
            .frame(height: 82 * controlScale)
            Spacer(minLength: 0)
            HStack(spacing: 0) {
                Image(systemName: "heart")
                    .font(.system(size: 19, weight: .medium))
                Spacer()
                Image(systemName: "ellipsis")
                    .font(.system(size: 19, weight: .semibold))
            }
            .foregroundStyle(.white.opacity(0.65))
            .frame(height: 50 * controlScale)
        }
        .frame(width: controlsWidth)
        .frame(height: controlsHeight)
        .opacity(0.96)
    }

    private var durationText: String {
        let seconds = track.duration
        guard seconds.isFinite, seconds > 0 else { return "0:00" }
        let total = Int(min(seconds, 35_999_999).rounded())
        return String(format: "%d:%02d", total / 60, total % 60)
    }
}

/// Shown while the next page has to be fetched first: the next Qishui
/// recommendation batch or a Personal FM refill.
struct NowPlayingUpNextLoadingPage: View {
    let width: CGFloat
    let height: CGFloat

    var body: some View {
        ZStack {
            LinearGradient(
                colors: [Color(red: 0.14, green: 0.14, blue: 0.18),
                         Color(red: 0.06, green: 0.06, blue: 0.08)],
                startPoint: .top, endPoint: .bottom)
            VStack(spacing: 16) {
                ProgressView()
                    .progressViewStyle(.circular)
                    .tint(.white)
                    .scaleEffect(1.15)
                Text("正在加载下一首…")
                    .font(.system(size: 15, weight: .medium))
                    .foregroundStyle(.white.opacity(0.75))
            }
        }
        .frame(width: width, height: height)
        .clipped()
    }
}
#endif
