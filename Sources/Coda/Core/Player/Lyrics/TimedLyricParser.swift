// SPDX-License-Identifier: GPL-3.0-only
// Adapted from youshen2/MeloX, commit a41ea0e1e1fa69fb543d827b853fe3aff5420951.
// Source: MeloX/Core/Lyrics/LyricParser.swift
// Adapted for integration with Coda. See ThirdPartyNotices/MeloX.md.
import Foundation

enum TimedLyricParser {
    static func parse(
        yrc: String,
        lrc: String,
        translatedYRC: String = "",
        translatedLRC: String = "",
        romanizedYRC: String = "",
        romanizedLRC: String = "",
        duetLRC: String? = nil
    ) -> [TimedLyricLine] {
        let synchronizedLines = parseYRC(yrc)
        let lineSynchronizedLines = parseLRC(lrc)
        let lines = synchronizedLines.isEmpty ? lineSynchronizedLines : synchronizedLines
        guard !lines.isEmpty else { return [] }

        let translatedLines = attachSecondaryLyrics(
            synchronizedSource: translatedYRC,
            lineSynchronizedSource: translatedLRC,
            synchronizedOriginalLines: synchronizedLines,
            lineSynchronizedOriginalLines: lineSynchronizedLines,
            to: lines,
            kind: .translation
        )
        let romanizedLines = attachSecondaryLyrics(
            synchronizedSource: romanizedYRC,
            lineSynchronizedSource: romanizedLRC,
            synchronizedOriginalLines: synchronizedLines,
            lineSynchronizedOriginalLines: lineSynchronizedLines,
            to: translatedLines,
            kind: .romanization
        )
        let annotatedLines = attachRomanizationTimings(
            parseYRC(romanizedYRC),
            to: romanizedLines
        )
        return LyricDuetParser.apply(
            lrc: duetLRC ?? lrc,
            to: annotatedLines
        )
    }

    static func parseLRC(_ source: String) -> [TimedLyricLine] {
        let offset = lrcOffset(in: source)
        let lines = source
            .split(whereSeparator: \Character.isNewline)
            .flatMap { parseLRCLines($0, offset: offset) }
            .sorted { $0.time < $1.time }
        return inferringDurations(
            in: assigningStableIDs(to: sanitized(lines), kind: "lrc")
        )
    }

    /// `[offset:+/-milliseconds]`: a positive offset shifts lyrics
    /// earlier. It used to be ignored, so offset-tagged files (a
    /// common LRCLIB/community variant) played systematically late
    /// or early by the tagged amount. Bounded to a sane shift so a
    /// corrupt tag cannot move every line off the song.
    private static func lrcOffset(in source: String) -> TimeInterval {
        let range = NSRange(source.startIndex..., in: source)
        guard let match = lrcOffsetExpression.firstMatch(in: source, range: range),
              let valueRange = Range(match.range(at: 1), in: source),
              let milliseconds = Double(source[valueRange]) else { return 0 }
        return min(max(milliseconds / 1_000, -30), 30)
    }

    /// Provider text is untrusted layout input: a corrupt or
    /// hostile line (100k characters, timestamps past any song)
    /// must not hang lyric layout or pin a line active for hours.
    private static func sanitized(_ lines: [TimedLyricLine]) -> [TimedLyricLine] {
        // Cap after dropping invalid lines: prefixing first let
        // 10k junk lines discard every valid line after them.
        Array(lines.lazy.compactMap { line -> TimedLyricLine? in
            guard line.time.isFinite else { return nil }
            let time = min(max(line.time, 0), 6 * 3_600)
            let duration = line.duration.flatMap {
                $0.isFinite && $0 > 0 ? min($0, 180) : nil
            }
            let syllables = sanitizedSyllables(line.syllables)
            let text = syllables.isEmpty
                ? String(line.text.prefix(2_000))
                : syllables.map(\.text).joined()
            guard !text.trimmingCharacters(in: .whitespaces).isEmpty else { return nil }
            return TimedLyricLine(
                id: line.id, time: time, duration: duration,
                timingKind: line.timingKind, text: text,
                syllables: syllables,
                romanization: line.romanization.map { String($0.prefix(2_000)) },
                // Romanization syllables and the background vocal
                // bypassed sanitizing entirely: NaN/inf timings and
                // unbounded text reached layout through them.
                romanizationSyllables: sanitizedSyllables(line.romanizationSyllables),
                translation: line.translation.map { String($0.prefix(2_000)) },
                agent: line.agent,
                backgroundVocal: line.backgroundVocal.map(sanitizedBackgroundVocal))
        }.prefix(10_000))
    }

    private static func sanitizedSyllables(_ input: [LyricSyllable]) -> [LyricSyllable] {
        var remaining = 2_000
        var syllables: [LyricSyllable] = []
        var previousStart = 0.0
        for syllable in input {
            guard remaining > 0 else { break }
            let text = String(syllable.text.prefix(remaining))
            guard !text.isEmpty else { continue }
            remaining -= text.count
            // Out-of-order word timings keep their reading
            // order; starts only move forward so the karaoke
            // front never jumps backwards mid-line.
            let start = min(max(syllable.startTime.isFinite ? syllable.startTime : previousStart,
                                previousStart), 6 * 3_600)
            let end = syllable.endTime.isFinite
                ? min(max(syllable.endTime, start), start + 60)
                : start
            syllables.append(LyricSyllable(text: text, startTime: start, endTime: end))
            previousStart = start
        }
        return syllables
    }

    private static func sanitizedBackgroundVocal(
        _ vocal: LyricBackgroundVocal
    ) -> LyricBackgroundVocal {
        LyricBackgroundVocal(
            time: vocal.time.isFinite ? min(max(vocal.time, 0), 6 * 3_600) : 0,
            duration: vocal.duration.flatMap {
                $0.isFinite && $0 > 0 ? min($0, 180) : nil
            },
            text: String(vocal.text.prefix(2_000)),
            syllables: sanitizedSyllables(vocal.syllables),
            translation: vocal.translation.map { String($0.prefix(2_000)) },
            position: vocal.position)
    }

    static func parseYRC(_ source: String) -> [TimedLyricLine] {
        let lines = source
            .split(whereSeparator: \Character.isNewline)
            .compactMap { rawLine in
                let line = String(rawLine).trimmingCharacters(in: .whitespacesAndNewlines)
                if line.first == "{" {
                    return parseYRCCredits(line)
                }
                return parseYRCSyllableLine(line)
            }
            .sorted { $0.time < $1.time }
        return assigningStableIDs(to: sanitized(lines), kind: "yrc")
    }

    private static func assigningStableIDs(
        to lines: [TimedLyricLine],
        kind: String
    ) -> [TimedLyricLine] {
        var occurrenceBySignature: [String: Int] = [:]
        return lines.map { line in
            let signature = "\(line.time.bitPattern):\(stableTextHash(line.text))"
            let occurrence = occurrenceBySignature[signature, default: 0]
            occurrenceBySignature[signature] = occurrence + 1
            return TimedLyricLine(
                id: "\(kind):\(signature):\(occurrence)",
                copying: line
            )
        }
    }

    private static func stableTextHash(_ text: String) -> String {
        TimedLyricLine.stableTextHash(text)
    }

    private static func parseLRCLines(_ rawLine: Substring, offset: TimeInterval = 0) -> [TimedLyricLine] {
        let line = String(rawLine)
        let storage = line as NSString
        // Only the leading run of timestamps is timing. Matching
        // anywhere dropped sung text before a bracketed time
        // mentioned in the lyric itself and treated the mention
        // as a repeat stamp.
        guard let prefix = lrcPrefixExpression.firstMatch(
            in: line, range: NSRange(line.startIndex..., in: line)) else { return [] }
        let matches = lrcTimestampExpression.matches(in: line, range: prefix.range)
        guard !matches.isEmpty else { return [] }

        let textStart = NSMaxRange(prefix.range)
        // Enhanced LRC embeds per-word `<mm:ss.xx>` tags in the
        // text; shown literally they read as garbage between words.
        let text = storage.substring(from: textStart)
            .replacingOccurrences(
                of: #"<\d+:\d+(?:[\.:]\d+)?>"#, with: "",
                options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)
        guard !text.isEmpty else { return [] }

        return matches.compactMap { match in
            guard let minutes = integer(in: match.range(at: 1), from: storage) else {
                return nil
            }
            let rawSeconds = storage.substring(with: match.range(at: 2))
                .replacingOccurrences(of: ":", with: ".")
            guard let seconds = Double(rawSeconds) else { return nil }
            return TimedLyricLine(
                time: max(Double(minutes) * 60 + seconds - offset, 0),
                timingKind: .lineSynchronized,
                text: text
            )
        }
    }

    private static func inferringDurations(in lines: [TimedLyricLine]) -> [TimedLyricLine] {
        lines.enumerated().map { index, line in
            let nextLineTime = index + 1 < lines.count
                ? lines[index + 1].time
                : nil
            let inferredDuration = nextLineTime.flatMap { nextTime in
                let duration = nextTime - line.time
                // A long instrumental gap is not sung content:
                // uncapped, pseudo-syllable karaoke stretched one
                // line's highlight across the whole break.
                return duration > 0 ? min(duration, 30) : nil
            } ?? estimatedLastLineDuration(for: line.text)

            return TimedLyricLine(
                id: line.id,
                time: line.time,
                duration: inferredDuration,
                timingKind: line.timingKind,
                text: line.text,
                syllables: line.syllables,
                romanization: line.romanization,
                romanizationSyllables: sanitizedSyllables(line.romanizationSyllables),
                translation: line.translation,
                agent: line.agent,
                backgroundVocal: line.backgroundVocal
            )
        }
    }

    private static func estimatedLastLineDuration(for text: String) -> TimeInterval {
        LyricVocalDurationEstimator.estimatedDuration(for: text)
    }

    private static func parseYRCSyllableLine(_ line: String) -> TimedLyricLine? {
        guard line.first == "[",
              let closingBracket = line.firstIndex(of: "]") else { return nil }

        let lineTiming = line[line.index(after: line.startIndex)..<closingBracket]
            .split(separator: ",", omittingEmptySubsequences: false)
        guard lineTiming.count >= 2,
              let lineStartMS = Int(lineTiming[0]),
              let lineDurationMS = Int(lineTiming[1]) else { return nil }

        let content = String(line[line.index(after: closingBracket)...])
        let contentRange = NSRange(content.startIndex..., in: content)
        let matches = syllableExpression.matches(in: content, range: contentRange)
        guard !matches.isEmpty else {
            let text = content.trimmingCharacters(in: .whitespaces)
            guard !text.isEmpty else { return nil }
            return TimedLyricLine(
                time: seconds(fromMilliseconds: lineStartMS),
                duration: seconds(fromMilliseconds: lineDurationMS),
                text: text
            )
        }

        let textStorage = content as NSString
        // Untimed text before the first syllable tag (a backing
        // vocal "(和声)" run) used to be dropped entirely; attach
        // it to the first timed syllable, as the QRC normalizer
        // already does for its layout.
        let leadingText = matches.first.map {
            textStorage.substring(to: $0.range.location)
        } ?? ""
        var syllables: [LyricSyllable] = []
        for (index, match) in matches.enumerated() {
            let textStart = NSMaxRange(match.range)
            let textEnd = index + 1 < matches.count
                ? matches[index + 1].range.location
                : textStorage.length
            guard textEnd >= textStart else { continue }
            let text = textStorage.substring(
                with: NSRange(location: textStart, length: textEnd - textStart)
            )
            guard !text.isEmpty else { continue }
            guard let startMilliseconds = integer(in: match.range(at: 1), from: textStorage),
                  let durationMilliseconds = integer(in: match.range(at: 2), from: textStorage) else {
                // Corrupt timing (e.g. digits overflowing Int) must
                // not delete the sung text with the syllable: fold
                // it into the previous syllable, or keep it at the
                // line start when it is the first.
                if let last = syllables.last {
                    syllables[syllables.count - 1] = LyricSyllable(
                        text: last.text + text,
                        startTime: last.startTime, endTime: last.endTime)
                } else {
                    let start = seconds(fromMilliseconds: lineStartMS)
                    syllables.append(LyricSyllable(
                        text: text, startTime: start, endTime: start))
                }
                continue
            }
            let startTime = seconds(fromMilliseconds: startMilliseconds)
            syllables.append(LyricSyllable(
                text: text,
                startTime: startTime,
                endTime: startTime + seconds(fromMilliseconds: durationMilliseconds)
            ))
        }

        guard !syllables.isEmpty else { return nil }
        if !leadingText.isEmpty {
            let first = syllables[0]
            syllables[0] = LyricSyllable(
                text: leadingText + first.text,
                startTime: first.startTime, endTime: first.endTime)
        }
        return TimedLyricLine(
            time: seconds(fromMilliseconds: lineStartMS),
            duration: seconds(fromMilliseconds: lineDurationMS),
            text: syllables.map(\.text).joined(),
            syllables: syllables
        )
    }

    private static func attachSecondaryLyrics(
        synchronizedSource: String,
        lineSynchronizedSource: String,
        synchronizedOriginalLines: [TimedLyricLine],
        lineSynchronizedOriginalLines: [TimedLyricLine],
        to lines: [TimedLyricLine],
        kind: SecondaryLyricKind
    ) -> [TimedLyricLine] {
        let synchronizedSecondaryLines = parseYRC(synchronizedSource)
        let synchronizedFallback = synchronizedSecondaryLines.isEmpty
            ? parseLRC(synchronizedSource)
            : synchronizedSecondaryLines
        let lineSynchronizedSecondaryLines = parseLRC(
            lineSynchronizedSource
        )

        let directlyAnnotatedLines = attachSecondaryLines(
            synchronizedFallback,
            to: lines,
            kind: kind
        )
        guard !lineSynchronizedSecondaryLines.isEmpty else {
            return directlyAnnotatedLines
        }

        if synchronizedOriginalLines.isEmpty
            || lineSynchronizedOriginalLines.isEmpty {
            return attachSecondaryLines(
                lineSynchronizedSecondaryLines,
                to: directlyAnnotatedLines,
                kind: kind
            )
        }

        let annotatedOriginalLines = attachSecondaryLines(
            lineSynchronizedSecondaryLines,
            to: lineSynchronizedOriginalLines,
            kind: kind
        )
        let canonicallyAnnotatedLines = transferSecondaryLyrics(
            from: annotatedOriginalLines,
            to: directlyAnnotatedLines,
            kind: kind
        )
        return fillMissingSecondaryLyrics(
            in: canonicallyAnnotatedLines,
            from: directlyAnnotatedLines,
            kind: kind
        )
    }

    private static func attachSecondaryLines(
        _ secondaryLines: [TimedLyricLine],
        to lines: [TimedLyricLine],
        kind: SecondaryLyricKind
    ) -> [TimedLyricLine] {
        guard !secondaryLines.isEmpty, !lines.isEmpty else { return lines }

        var lineIndex = 0
        var secondaryTextByLineIndex: [Int: String] = [:]
        var secondaryDistanceByLineIndex: [Int: TimeInterval] = [:]
        for secondaryLine in secondaryLines {
            while lineIndex + 1 < lines.count {
                let currentDistance = abs(
                    lines[lineIndex].time - secondaryLine.time
                )
                let nextDistance = abs(
                    lines[lineIndex + 1].time - secondaryLine.time
                )
                let shouldAdvance = nextDistance < currentDistance
                    || (nextDistance == currentDistance
                        && !lines[lineIndex].isSyllableSynced
                        && lines[lineIndex + 1].isSyllableSynced)
                guard shouldAdvance else { break }
                lineIndex += 1
            }

            let line = lines[lineIndex]
            let normalizedSecondaryText = secondaryLine.text
                .trimmingCharacters(in: .whitespacesAndNewlines)
            // Closest wins, not first: a stray secondary line
            // 0.6 s early used to claim the slot and the exact
            // timestamp match after it was dropped.
            let distance = abs(line.time - secondaryLine.time)
            guard distance <= annotationTolerance,
                  !normalizedSecondaryText.isEmpty,
                  normalizedSecondaryText
                    != line.text.trimmingCharacters(
                        in: .whitespacesAndNewlines
                    ),
                  distance < (secondaryDistanceByLineIndex[lineIndex] ?? .infinity) else {
                continue
            }
            secondaryTextByLineIndex[lineIndex] = normalizedSecondaryText
            secondaryDistanceByLineIndex[lineIndex] = distance
        }

        return lines.enumerated().map { index, line in
            kind.attaching(
                secondaryTextByLineIndex[index] ?? kind.text(in: line),
                to: line
            )
        }
    }

    private static func attachRomanizationTimings(
        _ romanizedLines: [TimedLyricLine],
        to lines: [TimedLyricLine]
    ) -> [TimedLyricLine] {
        let timedRomanizedLines = romanizedLines.filter {
            !$0.syllables.isEmpty
        }
        guard !timedRomanizedLines.isEmpty else { return lines }

        var lineIndex = 0
        var romanizedLineByIndex: [Int: TimedLyricLine] = [:]
        for romanizedLine in timedRomanizedLines {
            while lineIndex + 1 < lines.count,
                  abs(lines[lineIndex + 1].time - romanizedLine.time)
                    < abs(lines[lineIndex].time - romanizedLine.time) {
                lineIndex += 1
            }

            guard abs(lines[lineIndex].time - romanizedLine.time)
                    <= romanizationTimingTolerance,
                  romanizedLineByIndex[lineIndex] == nil else {
                continue
            }
            romanizedLineByIndex[lineIndex] = romanizedLine
        }

        return lines.enumerated().map { index, line in
            guard let romanizedLine = romanizedLineByIndex[index] else {
                return line
            }
            return line.attachingRomanization(
                romanizedLine.text,
                romanizationSyllables: romanizedLine.syllables
            )
        }
    }

    /// Standard secondary lyrics (`tlyric` and `romalrc`) share the ordinary
    /// LRC timeline while the displayed lyric may use YRC. Match the annotated
    /// LRC back to YRC by normalized original text first, then use a narrow
    /// timestamp fallback.
    private static func transferSecondaryLyrics(
        from sourceLines: [TimedLyricLine],
        to targetLines: [TimedLyricLine],
        kind: SecondaryLyricKind
    ) -> [TimedLyricLine] {
        guard !sourceLines.isEmpty, !targetLines.isEmpty else { return targetLines }

        var minimumTargetIndex = 0
        var secondaryTextByTargetIndex: [Int: String] = [:]
        // Normalized once: recomputing inside the candidate filter
        // made a long lyric sheet quadratic in folding work.
        let normalizedTargets = targetLines.map { normalizedLyricText($0.text) }
        for sourceLine in sourceLines {
            guard let secondaryText = kind.text(in: sourceLine),
                  minimumTargetIndex < targetLines.count else { continue }

            // Targets are time-sorted; only the ±textMatchWindow
            // slice can match either rule. Scanning the whole tail
            // per source line was quadratic on long lyric sheets.
            while minimumTargetIndex < targetLines.count,
                  targetLines[minimumTargetIndex].time < sourceLine.time - textMatchWindow {
                minimumTargetIndex += 1
            }
            var candidateEnd = minimumTargetIndex
            while candidateEnd < targetLines.count,
                  targetLines[candidateEnd].time <= sourceLine.time + textMatchWindow {
                candidateEnd += 1
            }
            let candidateRange = minimumTargetIndex..<candidateEnd
            let normalizedSource = normalizedLyricText(sourceLine.text)
            let textMatchedIndex = candidateRange
                .filter { index in
                    guard !normalizedSource.isEmpty else { return false }
                    let targetLine = targetLines[index]
                    return abs(targetLine.time - sourceLine.time) <= textMatchWindow
                        && normalizedTargets[index] == normalizedSource
                }
                .min { left, right in
                    abs(targetLines[left].time - sourceLine.time)
                        < abs(targetLines[right].time - sourceLine.time)
                }

            let targetIndex = textMatchedIndex ?? candidateRange
                .filter { index in
                    let targetLine = targetLines[index]
                    return targetLine.isSyllableSynced
                        && abs(targetLine.time - sourceLine.time)
                            <= annotationTolerance
                }
                .min { left, right in
                    abs(targetLines[left].time - sourceLine.time)
                        < abs(targetLines[right].time - sourceLine.time)
                }

            guard let targetIndex else { continue }
            secondaryTextByTargetIndex[targetIndex] = secondaryText
            minimumTargetIndex = targetIndex + 1
        }

        return targetLines.enumerated().map { index, line in
            kind.attaching(
                secondaryTextByTargetIndex[index] ?? kind.text(in: line),
                to: line
            )
        }
    }

    private static func fillMissingSecondaryLyrics(
        in primaryLines: [TimedLyricLine],
        from fallbackLines: [TimedLyricLine],
        kind: SecondaryLyricKind
    ) -> [TimedLyricLine] {
        guard primaryLines.count == fallbackLines.count else { return primaryLines }

        return primaryLines.indices.map { index in
            let primaryLine = primaryLines[index]
            let fallbackLine = fallbackLines[index]
            guard kind.text(in: primaryLine) == nil,
                  let fallbackText = kind.text(in: fallbackLine) else {
                return primaryLine
            }

            let normalizedFallback = normalizedLyricText(fallbackText)
            let neighboringRange = max(index - 1, 0)...min(
                index + 1,
                primaryLines.count - 1
            )
            let isDuplicateOfNeighbor = neighboringRange.contains { neighborIndex in
                guard let neighborText = kind.text(
                    in: primaryLines[neighborIndex]
                ) else {
                    return false
                }
                return normalizedLyricText(neighborText)
                    == normalizedFallback
            }
            guard !isDuplicateOfNeighbor else {
                return primaryLine
            }
            return kind.attaching(fallbackText, to: primaryLine)
        }
    }

    private static func normalizedLyricText(_ text: String) -> String {
        text
            .folding(
                options: [.caseInsensitive, .diacriticInsensitive, .widthInsensitive],
                locale: .current
            )
            .unicodeScalars
            .filter(CharacterSet.alphanumerics.contains)
            .map(String.init)
            .joined()
    }

    private static func parseYRCCredits(_ line: String) -> TimedLyricLine? {
        guard let data = line.data(using: .utf8),
              let credits = try? JSONDecoder().decode(YRCCredits.self, from: data) else {
            return nil
        }

        let text = credits.items.compactMap(\.text).joined()
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return nil }
        return TimedLyricLine(
            time: seconds(fromMilliseconds: credits.timestamp),
            text: text
        )
    }

    private static func integer(in range: NSRange, from string: NSString) -> Int? {
        guard range.location != NSNotFound else { return nil }
        return Int(string.substring(with: range))
    }

    private static func seconds(fromMilliseconds milliseconds: Int) -> TimeInterval {
        TimeInterval(milliseconds) / 1_000
    }

    /// YRC stores `(start,duration,metadata)` while QQ QRC stores
    /// `(start,duration)`. Both timelines use absolute millisecond offsets.
    private static let syllableExpression = try! NSRegularExpression(
        pattern: #"\((\d+),(\d+)(?:,[^)]*)?\)"#
    )

    private static let lrcTimestampExpression = try! NSRegularExpression(
        pattern: #"\[(\d+):(\d+(?:[\.:]\d+)?)\]"#
    )

    /// The leading run of LRC timestamps (repeat stamps included).
    private static let lrcPrefixExpression = try! NSRegularExpression(
        pattern: #"^\s*(?:\[\d+:\d+(?:[\.:]\d+)?\]\s*)+"#
    )

    private static let lrcOffsetExpression = try! NSRegularExpression(
        pattern: #"(?im)^\s*\[offset:\s*([+-]?\d+(?:\.\d+)?)\s*\]"#
    )

    /// Secondary lyric tracks occasionally differ from the YRC line header by
    /// a few hundred milliseconds. A narrow tolerance preserves alignment
    /// while avoiding reuse across neighboring lyric lines.
    private static let annotationTolerance: TimeInterval = 0.75
    /// Apple rejects transliteration lines whose authored start time does not
    /// match the primary line. Keep a tiny allowance for millisecond parsing,
    /// then fall back to a static annotation instead of inventing timings.
    private static let romanizationTimingTolerance: TimeInterval = 0.01
    private static let textMatchWindow: TimeInterval = 5
}

private enum SecondaryLyricKind {
    case translation
    case romanization

    func text(in line: TimedLyricLine) -> String? {
        switch self {
        case .translation:
            line.translation
        case .romanization:
            line.romanization
        }
    }

    func attaching(_ text: String?, to line: TimedLyricLine) -> TimedLyricLine {
        switch self {
        case .translation:
            line.attachingTranslation(text)
        case .romanization:
            line.attachingRomanization(text)
        }
    }
}

private struct YRCCredits: Decodable {
    struct Item: Decodable {
        let text: String?

        private enum CodingKeys: String, CodingKey {
            case text = "tx"
        }
    }

    let timestamp: Int
    let items: [Item]

    private enum CodingKeys: String, CodingKey {
        case timestamp = "t"
        case items = "c"
    }
}
