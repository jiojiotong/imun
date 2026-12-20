// SPDX-License-Identifier: GPL-3.0-only
// Adapted from youshen2/MeloX, commit a41ea0e1e1fa69fb543d827b853fe3aff5420951.
// Source: MeloX/Core/Lyrics/QRCLyricNormalizer.swift
// Changes: prefixed types for Coda and Swift 5 compatibility.
import Foundation

/// Converts QQ's `text(start,duration)` word layout into the NetEase-style
/// `(start,duration,metadata)text` layout consumed by `LyricParser`.
enum QRCLyricNormalizer {
    static func normalize(_ source: String) -> String {
        source.split(whereSeparator: \.isNewline).compactMap { rawLine in
            normalizeLine(String(rawLine))
        }.joined(separator: "\n")
    }

    private static func normalizeLine(_ rawLine: String) -> String? {
        // A leading space/BOM-ish indent dropped the whole line.
        let line = rawLine.trimmingCharacters(in: .whitespaces)
        let range = NSRange(line.startIndex..., in: line)
        guard let lineMatch = lineExpression.firstMatch(in: line, range: range),
              let startRange = Range(lineMatch.range(at: 1), in: line),
              let durationRange = Range(lineMatch.range(at: 2), in: line),
              let contentRange = Range(lineMatch.range(at: 3), in: line) else {
            return nil
        }
        let content = String(line[contentRange])
        let storage = content as NSString
        let matches = wordExpression.matches(
            in: content,
            range: NSRange(content.startIndex..., in: content)
        )
        guard !matches.isEmpty else { return line }

        // Untimed text around the timed words -- a parenthesised
        // backing vocal before the first timing, a trailing shout
        // after the last -- used to be dropped entirely. Attach it
        // to the neighbouring timed word so no sung text is lost.
        var words: [(start: String, duration: String, text: String)] = []
        var cursor = 0
        for match in matches {
            guard let textRange = Range(match.range(at: 1), in: content),
                  let startRange = Range(match.range(at: 2), in: content),
                  let durationRange = Range(match.range(at: 3), in: content) else {
                continue
            }
            let gap = match.range.location > cursor
                ? storage.substring(with: NSRange(location: cursor,
                    length: match.range.location - cursor))
                : ""
            let text = gap + String(content[textRange])
            cursor = NSMaxRange(match.range)
            if text.isEmpty, !words.isEmpty {
                continue
            }
            words.append((String(content[startRange]),
                          String(content[durationRange]), text))
        }
        if cursor < storage.length, !words.isEmpty {
            words[words.count - 1].text += storage.substring(from: cursor)
        }
        let joined = words
            .filter { !$0.text.isEmpty }
            .map { "(\($0.start),\($0.duration),0)\($0.text)" }
            .joined()
        guard !joined.isEmpty else { return nil }
        return "[\(line[startRange]),\(line[durationRange])]\(joined)"
    }

    private static let lineExpression = try! NSRegularExpression(
        pattern: #"^\[(\d+),(\d+)\](.*)$"#
    )
    private static let wordExpression = try! NSRegularExpression(
        pattern: #"([^()]*)\((\d+),(\d+)\)"#
    )
}
