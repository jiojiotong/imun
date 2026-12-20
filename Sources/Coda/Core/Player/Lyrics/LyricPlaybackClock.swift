// SPDX-License-Identifier: GPL-3.0-only
// Adapted from youshen2/MeloX, commit a41ea0e1e1fa69fb543d827b853fe3aff5420951.
// Source: MeloX/Core/Playback/Session/PlaybackTimelineClock.swift
// Adapted for integration with Coda. See ThirdPartyNotices/MeloX.md.
import Foundation

/// Smoothly projects playback time between actual engine samples. Every new
/// sample replaces the anchor; this type never guesses whether drift occurred.
struct LyricPlaybackClock: Sendable {
    private var anchorPosition: TimeInterval = 0
    private var anchorDate = Date()
    private var playbackRate: Double = 0

    mutating func reanchor(
        to position: TimeInterval,
        rate: Double,
        at date: Date = Date()
    ) {
        anchorPosition = position.isFinite
            ? min(max(position, 0), 24 * 3_600)
            : 0
        // Cap like LyricsCursor does: an unbounded rate projected
        // the position to infinity between engine samples.
        playbackRate = rate.isFinite
            ? min(max(rate, 0), 4)
            : 0
        anchorDate = date
    }

    func position(
        at date: Date = Date(),
        duration: TimeInterval
    ) -> TimeInterval {
        let elapsed = max(
            date.timeIntervalSince(anchorDate),
            0
        )
        let projected = anchorPosition + elapsed * playbackRate
        let estimated = projected.isFinite ? max(projected, 0) : anchorPosition
        guard duration.isFinite, duration > 0 else {
            return estimated
        }
        return min(estimated, duration)
    }
}
