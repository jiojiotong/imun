// SPDX-License-Identifier: GPL-3.0-only
// Adapted from youshen2/MeloX NowPlayingPortraitArtwork.swift at
// 09713edb847a0f0a3515a34f779cc630d4fe5985. See ThirdPartyNotices/MeloX.md.
import SwiftUI

#if os(iOS)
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
    static let borderOpacity: Double = 0.28
    static let borderWidth: CGFloat = 0.5
}

/// Portrait artwork backed by the already-loaded cover image.
struct NowPlayingPortraitArtwork: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    let image: PlatformImage?
    let isArtworkPage: Bool
    let isPlaying: Bool
    var isPhoneCard: Bool = false
    var panelHeight: CGFloat = 0
    var trackID: Int? = nil

    @State private var bounceScale: CGFloat = 1

    var body: some View {
        ZStack {
            Rectangle().fill(.white.opacity(0.06))
                .overlay {
                    if image == nil {
                        Image(systemName: "music.note")
                            .font(.system(size: isPhoneCard && isArtworkPage ? min(96, max(48, panelHeight * 0.2)) : 48, weight: .light))
                            .foregroundStyle(.white.opacity(0.3))
                    }
                }
            if let image {
                Image(platformImage: image)
                    .resizable()
                    .aspectRatio(contentMode: .fill)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .scaleEffect(bounceScale)
        // Clip after scaling so the bounce pulse zooms inside the
        // card instead of pushing past its bounds. Scaling about
        // the centre would push the bottom edge past the frame by
        // 2.75% of its height at the 1.055 peak: on the phone card
        // that eats most of the song title's 20pt top padding, and
        // on a large iPad card (~960pt) it exceeds the padding
        // outright and slices across the title. Clipping to the
        // rounded card shape (not the bare frame) also keeps the
        // corners rounded while the image pulses; the small header
        // artwork never bounces, so for it this is the plain
        // rounded clip it always had.
        .clipShape(cardShape)
        // Border after the clip/scale so it stays pinned to the
        // card edge while the image pulses underneath it, instead
        // of scaling out of the clip and vanishing at the peak.
        .overlay {
            cardShape.strokeBorder(.white.opacity(isArtworkPage ? NowPlayingArtworkCardMetrics.borderOpacity : 0),
                                   lineWidth: NowPlayingArtworkCardMetrics.borderWidth)
        }
        .shadow(color: .black.opacity(shadowOpacity), radius: shadowRadius, y: shadowOffset)
        .animation(reduceMotion ? nil : .easeInOut(duration: 0.3), value: isPlaying)
        .task(id: ArtworkBounceID(isArtworkPage: isArtworkPage, trackID: trackID)) { await animateBounce() }
        .onChange(of: reduceMotion) { reduced in
            if reduced { resetBounce() }
        }
    }

    private struct ArtworkBounceID: Equatable {
        let isArtworkPage: Bool
        let trackID: Int?
    }
    private var shouldBounce: Bool { isArtworkPage && isPlaying && !reduceMotion }
    private var cardShape: RoundedRectangle {
        RoundedRectangle(cornerRadius: isArtworkPage ? NowPlayingArtworkCardMetrics.cornerRadius : 12,
                         style: .continuous)
    }
    // The phone card now floats over the blurred backdrop like the
    // iPad card always did, so both cast the same shadow; the small
    // header artwork stays flat.
    private var shadowOpacity: Double { isArtworkPage ? (isPlaying ? 0.34 : 0.18) : 0 }
    private var shadowRadius: CGFloat { isArtworkPage ? (isPlaying ? 26 : 14) : 0 }
    private var shadowOffset: CGFloat { isArtworkPage ? (isPlaying ? 15 : 8) : 0 }

    private func resetBounce() {
        var transaction = Transaction(animation: nil)
        transaction.disablesAnimations = true
        withTransaction(transaction) { bounceScale = 1 }
    }

    private func animateBounce() async {
        resetBounce()
        guard shouldBounce else { return }
        await Task.yield()
        guard !Task.isCancelled else { return }
        withAnimation(.easeOut(duration: 0.17)) { bounceScale = 1.055 }
        do { try await Task.sleep(for: .milliseconds(170)) }
        catch { return }
        guard !Task.isCancelled else { return }
        if #available(iOS 17, *) {
            withAnimation(.spring(duration: 0.42, bounce: 0.24)) { bounceScale = 1 }
        } else {
            // iOS 16 has no duration/bounce spring API.
            withAnimation(.spring(response: 0.42, dampingFraction: 0.76)) { bounceScale = 1 }
        }
    }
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
