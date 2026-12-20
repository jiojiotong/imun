// SPDX-License-Identifier: GPL-3.0-only
// Adapted from youshen2/MeloX, commit a41ea0e1e1fa69fb543d827b853fe3aff5420951.
// Source: MeloX/Core/Lyrics/LyricPlaybackTimeline.swift
// Adapted for integration with Coda. See ThirdPartyNotices/MeloX.md.
import Foundation

struct LyricPlaybackPosition: Equatable {
    let highlightedLyricID: TimedLyricLine.ID?
    let activeLyricIDs: Set<TimedLyricLine.ID>
    let nextTransitionTime: TimeInterval?
}

struct LyricFocusCascadeLineTiming: Equatable {
    let delay: TimeInterval
    let duration: TimeInterval
}

struct LyricFocusCascadeTiming: Equatable {
    let lineTimingsByLineOrder: [LyricFocusCascadeLineTiming]
    let usesBounce: Bool

    func lineTiming(for lineOrder: Int) -> LyricFocusCascadeLineTiming {
        guard !lineTimingsByLineOrder.isEmpty else {
            return LyricFocusCascadeLineTiming(delay: 0, duration: 0)
        }
        let index = min(
            max(lineOrder, lineTimingsByLineOrder.startIndex),
            lineTimingsByLineOrder.index(
                before: lineTimingsByLineOrder.endIndex
            )
        )
        return lineTimingsByLineOrder[index]
    }
}

enum LyricPlaybackTimeline {
    static func position(
        at playbackTime: TimeInterval,
        in inputLyrics: [TimedLyricLine]
    ) -> LyricPlaybackPosition {
        // NaN made every binary-search comparison false, landing
        // on index 0 with a spurious next-transition at the first
        // line; infinity highlighted the last line forever.
        guard playbackTime.isFinite, !inputLyrics.isEmpty else {
            return LyricPlaybackPosition(
                highlightedLyricID: nil,
                activeLyricIDs: [],
                nextTransitionTime: nil
            )
        }
        // The binary search below assumes sorted, finite line
        // times; provider timelines that violate it highlighted
        // the wrong line. Repair only when actually violated so
        // the common path stays allocation-free.
        let lyrics: [TimedLyricLine]
        if zip(inputLyrics, inputLyrics.dropFirst())
            .allSatisfy({ $0.time.isFinite && $0.time <= $1.time }),
           inputLyrics.last?.time.isFinite == true {
            lyrics = inputLyrics
        } else {
            lyrics = inputLyrics.filter { $0.time.isFinite }
                .sorted { $0.time < $1.time }
            guard !lyrics.isEmpty else {
                return LyricPlaybackPosition(
                    highlightedLyricID: nil, activeLyricIDs: [],
                    nextTransitionTime: nil)
            }
        }
        var lowerBound = lyrics.startIndex
        var upperBound = lyrics.endIndex
        while lowerBound < upperBound {
            let middleIndex = lowerBound + (upperBound - lowerBound) / 2
            if lyrics[middleIndex].time <= playbackTime {
                lowerBound = middleIndex + 1
            } else {
                upperBound = middleIndex
            }
        }

        let latestStartedLyricID = lowerBound > lyrics.startIndex
            ? lyrics[lyrics.index(before: lowerBound)].id
            : nil
        var activeLyrics = lyrics[..<lowerBound].filter { line in
            guard line.time <= playbackTime else { return false }
            switch line.timingKind {
            case .precise:
                guard let duration = line.duration,
                      duration.isFinite, duration > 0 else {
                    return line.id == latestStartedLyricID
                }
                return playbackTime < line.time + duration
            case .lineSynchronized:
                return line.id == latestStartedLyricID
            }
        }
        if activeLyrics.isEmpty,
           let latestStartedLyricID,
           let highlightedLine = lyrics[..<lowerBound].last(where: {
               $0.id == latestStartedLyricID
           }) {
            activeLyrics = [highlightedLine]
        }
        let highlightedLyricID = activeLyrics.last(where: {
            $0.agent?.alignment != .flipped
        })?.id ?? activeLyrics.last.map {
            inheritedFocusLyricID(
                for: $0,
                in: lyrics[..<lowerBound]
            )
        } ?? latestStartedLyricID
        let activeLyricIDs = Set(activeLyrics.map(\.id))
        let nextStartTime = lowerBound < lyrics.endIndex
            ? lyrics[lowerBound].time
            : nil
        let nextEndTime = activeLyrics.compactMap { line -> TimeInterval? in
            guard line.timingKind == .precise,
                  let duration = line.duration,
                  duration.isFinite, duration > 0 else {
                return nil
            }
            let end = line.time + duration
            return end > playbackTime ? end : nil
        }.min()
        // An infinite/NaN transition (corrupt precise duration or
        // line time) reached Task.sleep(.seconds(inf)) in the
        // cursor; only finite future transitions schedule a wake.
        let nextTransitionTime = [nextStartTime, nextEndTime]
            .compactMap { $0 }
            .filter { $0.isFinite && $0 > playbackTime }
            .min()
        return LyricPlaybackPosition(
            highlightedLyricID: highlightedLyricID,
            activeLyricIDs: activeLyricIDs,
            nextTransitionTime: nextTransitionTime
        )
    }

    /// Apple Music keeps overlapping lines in a selected-lines collection.
    /// A secondary agent that starts while another line is selected joins
    /// that selection instead of becoming a new scroll focus when the first
    /// line finishes. A secondary line that starts alone still owns focus.
    private static func inheritedFocusLyricID(
        for target: TimedLyricLine,
        in startedLyrics: ArraySlice<TimedLyricLine>
    ) -> TimedLyricLine.ID {
        typealias FocusEntry = (
            endTime: TimeInterval,
            ownerID: TimedLyricLine.ID,
            isPrimary: Bool
        )
        var overlappingEntries: [FocusEntry] = []

        for line in startedLyrics {
            overlappingEntries.removeAll {
                $0.endTime <= line.time
            }

            let isPrimary = line.agent?.alignment != .flipped
            let ownerID: TimedLyricLine.ID
            if isPrimary {
                ownerID = line.id
            } else if let primaryEntry = overlappingEntries.last(where: {
                $0.isPrimary
            }) {
                ownerID = primaryEntry.ownerID
            } else {
                ownerID = overlappingEntries.last?.ownerID ?? line.id
            }

            if line.id == target.id {
                return ownerID
            }

            guard line.timingKind == .precise,
                  let duration = line.duration,
                  duration.isFinite, duration > 0 else {
                continue
            }
            overlappingEntries.append(
                (
                    endTime: line.time + duration,
                    ownerID: ownerID,
                    isPrimary: isPrimary
                )
            )
        }

        return target.id
    }

    static func focusAnimationDuration(
        for highlightedLyricID: TimedLyricLine.ID?,
        in lyrics: [TimedLyricLine]
    ) -> TimeInterval {
        guard let availableDuration = availableFocusDuration(
            for: highlightedLyricID,
            in: lyrics
        ) else {
            return 0.3
        }

        return min(max(availableDuration * 0.35, 0.05), 0.3)
    }

    static func focusCascadeAnimationDuration(
        baseDuration: TimeInterval,
        preferredDuration: TimeInterval
    ) -> TimeInterval {
        let duration = baseDuration.isFinite
            ? max(baseDuration, 0)
            : 0
        let configuredDuration = preferredDuration.isFinite
            ? max(preferredDuration, 0)
            : 0
        return max(duration, configuredDuration)
    }

    static func focusCascadeTiming(
        maximumLineOrder: Int,
        preferredDelayPerLine: TimeInterval,
        preferredDelayIncreasePerLine: TimeInterval,
        followingLineBaseDelay: TimeInterval,
        preferredCatchUpCompletionRatio: Double,
        focusColorLeadTime: TimeInterval,
        baseAnimationDuration: TimeInterval,
        preferredAnimationDuration: TimeInterval,
        prefersBounce: Bool,
        snapThreshold: TimeInterval,
        remainingDuration: TimeInterval?
    ) -> LyricFocusCascadeTiming? {
        guard maximumLineOrder >= 0,
              preferredDelayPerLine.isFinite,
              preferredDelayPerLine >= 0,
              preferredDelayIncreasePerLine.isFinite,
              preferredDelayIncreasePerLine >= 0,
              followingLineBaseDelay.isFinite,
              followingLineBaseDelay >= 0,
              preferredCatchUpCompletionRatio.isFinite,
              focusColorLeadTime.isFinite,
              baseAnimationDuration.isFinite,
              baseAnimationDuration > 0 else {
            return nil
        }
        let delayPerLine = max(preferredDelayPerLine, 0)
        let delayIncreasePerLine = max(preferredDelayIncreasePerLine, 0)
        let baseDelayForFollowingLines = max(followingLineBaseDelay, 0)
        let catchUpCompletionRatio = min(
            max(preferredCatchUpCompletionRatio, 0),
            1
        )
        let fullAnimationDuration = focusCascadeAnimationDuration(
            baseDuration: baseAnimationDuration,
            preferredDuration: preferredAnimationDuration
        )
        guard let fullLineTimings = LyricFocusCascadePlanner.lineTimings(
            maximumLineOrder: maximumLineOrder,
            delayPerLine: delayPerLine,
            delayIncreasePerLine: delayIncreasePerLine,
            followingLineBaseDelay: baseDelayForFollowingLines,
            catchUpCompletionRatio: catchUpCompletionRatio,
            availableDuration: fullAnimationDuration
        ) else {
            return nil
        }
        let fullTiming = LyricFocusCascadeTiming(
            lineTimingsByLineOrder: fullLineTimings,
            usesBounce: prefersBounce
        )
        guard let remainingDuration, remainingDuration.isFinite else {
            return fullTiming
        }

        let availableDuration = remainingDuration
            - max(focusColorLeadTime, 0)
        let effectiveSnapThreshold = snapThreshold.isFinite
            ? max(snapThreshold, 0)
            : 0
        guard availableDuration.isFinite,
              availableDuration > 0,
              availableDuration >= effectiveSnapThreshold else {
            return nil
        }
        // Finish this cascade before the next lyric takes focus so a dense
        // timeline cannot leave the lower rows perpetually catching up.
        let availableAnimationDuration = min(
            fullAnimationDuration,
            availableDuration
        )
        guard let availableLineTimings = LyricFocusCascadePlanner.lineTimings(
            maximumLineOrder: maximumLineOrder,
            delayPerLine: delayPerLine,
            delayIncreasePerLine: delayIncreasePerLine,
            followingLineBaseDelay: baseDelayForFollowingLines,
            catchUpCompletionRatio: catchUpCompletionRatio,
            availableDuration: availableAnimationDuration
        ) else {
            return nil
        }
        return LyricFocusCascadeTiming(
            lineTimingsByLineOrder: availableLineTimings,
            usesBounce:
                prefersBounce
                    && availableAnimationDuration >= fullAnimationDuration
        )
    }

    static func remainingFocusDuration(
        for highlightedLyricID: TimedLyricLine.ID?,
        at playbackTime: TimeInterval,
        in lyrics: [TimedLyricLine]
    ) -> TimeInterval? {
        guard let highlightedLyricID,
              playbackTime.isFinite,
              let index = lyrics.firstIndex(where: { $0.id == highlightedLyricID }) else {
            return nil
        }
        let followingIndex = lyrics.index(after: index)
        guard followingIndex < lyrics.endIndex else { return nil }

        let remainingDuration = lyrics[followingIndex].time - playbackTime
        guard remainingDuration.isFinite else { return nil }
        return max(remainingDuration, 0)
    }

    private static func availableFocusDuration(
        for highlightedLyricID: TimedLyricLine.ID?,
        in lyrics: [TimedLyricLine]
    ) -> TimeInterval? {
        guard let highlightedLyricID,
              let index = lyrics.firstIndex(where: { $0.id == highlightedLyricID }) else {
            return nil
        }

        let followingIndex = lyrics.index(after: index)
        let availableDuration = followingIndex < lyrics.endIndex
            ? lyrics[followingIndex].time - lyrics[index].time
            : lyrics[index].duration
        guard let availableDuration,
              availableDuration.isFinite,
              availableDuration > 0 else {
            return nil
        }
        return availableDuration
    }
}
