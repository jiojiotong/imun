// SPDX-License-Identifier: GPL-3.0-only
// Adapted from youshen2/MeloX NowPlayingPortraitArtwork.swift at
// 09713edb847a0f0a3515a34f779cc630d4fe5985. See ThirdPartyNotices/MeloX.md.
import SwiftUI

#if os(iOS) || os(tvOS)
/// Card framing for the portrait artwork page: the cover sits inset
/// from the screen edges over the blurred backdrop instead of running
/// full-bleed, with rounded corners and a hairline border. Only the
/// horizontal inset is new layout: the card keeps the exact height
/// and vertical position the full-bleed panel had (the existing 34pt
/// top padding and the title's 20pt top padding already frame it
/// above and below), so the title, lyric capsule and controls below
/// do not move.
enum NowPlayingArtworkCardMetrics {
    static let horizontalMargin: CGFloat = 20
    static let cornerRadius: CGFloat = 18
    /// Faint top-light hairline only: a uniform bright border read as a
    /// hard frame pasted over the backdrop instead of the cover melting
    /// into its own blurred colours (the Qishui look).
    static let borderOpacity: Double = 0.16
    static let borderWidth: CGFloat = 0.5
}

/// Portrait artwork backed by the already-loaded cover image.
struct NowPlayingPortraitArtwork: View {
    let image: PlatformImage?
    let isArtworkPage: Bool
    let isPlaying: Bool
    var isPhoneCard: Bool = false
    var panelHeight: CGFloat = 0
    var trackID: Int? = nil
    /// The cover's dominant colour, cast as a soft glow around the card
    /// so its edge dissolves into the backdrop's matching hues instead
    /// of sitting on a black drop shadow.
    var glowColor: Color? = nil

    var body: some View {
        ZStack {
            Rectangle().fill(Theme.PlayerChrome.fill(0.06))
                .overlay {
                    if image == nil {
                        Image(systemName: "music.note")
                            .font(.system(size: isPhoneCard && isArtworkPage ? min(96, max(48, panelHeight * 0.2)) : 48, weight: .light))
                            .foregroundStyle(Theme.PlayerChrome.ink(0.3))
                    }
                }
            if let image {
                // A fill image reports a size larger than proposed in
                // one dimension; left as a ZStack child it grew the
                // stack past the card frame and the clip below (sized
                // to the grown stack) let the cover run full-bleed
                // with no side margins. Pin it inside a clear view
                // that takes exactly the proposed card size and clip
                // the overflow to that.
                Color.clear
                    .overlay {
                        Image(platformImage: image)
                            .resizable()
                            .aspectRatio(contentMode: .fill)
                    }
                    .clipped()
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        // Constant size: no bounce/scale on track change or
        // play/pause — the card never grows or shrinks.
        .clipShape(cardShape)
        .overlay {
            // Top light catches the upper edge and fades out by the
            // bottom, so there is no continuous hard outline.
            cardShape.strokeBorder(
                LinearGradient(
                    colors: [Theme.PlayerChrome.fill(isArtworkPage ? NowPlayingArtworkCardMetrics.borderOpacity : 0),
                             Theme.PlayerChrome.fill(isArtworkPage ? 0.03 : 0)],
                    startPoint: .top, endPoint: .bottom),
                lineWidth: NowPlayingArtworkCardMetrics.borderWidth)
        }
        // Coloured halo first (the cover bleeding into its backdrop),
        // then a much softer neutral shadow for depth.
        .shadow(color: (glowColor ?? .black).opacity(isArtworkPage ? 0.55 : 0),
                radius: 48, y: 10)
        .shadow(color: .black.opacity(shadowOpacity), radius: shadowRadius, y: shadowOffset)
    }

    private var cardShape: RoundedRectangle {
        RoundedRectangle(cornerRadius: isArtworkPage ? NowPlayingArtworkCardMetrics.cornerRadius : 12,
                         style: .continuous)
    }
    // The phone card now floats over the blurred backdrop like the
    // iPad card always did, so both cast the same shadow; the small
    // header artwork stays flat.
    private var shadowOpacity: Double { isArtworkPage ? 0.18 : 0 }
    private var shadowRadius: CGFloat { isArtworkPage ? 36 : 0 }
    private var shadowOffset: CGFloat { isArtworkPage ? 14 : 0 }

}

struct PortraitArtworkFrameKey: PreferenceKey {
    static let defaultValue: CGRect = .zero
    static func reduce(value: inout CGRect, nextValue: () -> CGRect) {
        let next = nextValue()
        if next.width > 0, next.height > 0 { value = next }
    }
}

/// Top edge of the visible metadata (song title) row in the portrait
/// artwork coordinate space, used to keep the shared artwork overlay from
/// ever covering the title.
struct PortraitMetadataTopKey: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        let next = nextValue()
        if next > 0 { value = next }
    }
}

struct PortraitLyricsEntranceID: Equatable {
    let expanded: Bool
    let trackID: Int?
    let prepared: Bool
}
#endif
