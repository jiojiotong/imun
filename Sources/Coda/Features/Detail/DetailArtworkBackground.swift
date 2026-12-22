// SPDX-License-Identifier: GPL-3.0-only
// Adapted from MeloX ArtworkAccentColorProvider.swift and PlaylistDetailContent.swift
// at 9c2f87b57b54ddbab76a4a53736f4840719a0947 (GPL-3.0-only).
// Copyright MeloX contributors. See ThirdPartyNotices/MeloX.md.
import SwiftUI
import CoreImage
import CoreImage.CIFilterBuiltins
import ImageIO

// Keep async results reference-backed and scalar-aligned. SIMD3<Double> in
// the SwiftUI task result triggers a task-allocation abort on device runtimes.
final class DetailArtworkAssets: @unchecked Sendable {
    let red: Double
    let green: Double
    let blue: Double
    let isDark: Bool
    let blurredImage: CGImage?

    init(red: Double, green: Double, blue: Double, isDark: Bool, blurredImage: CGImage?) {
        self.red = red
        self.green = green
        self.blue = blue
        self.isDark = isDark
        self.blurredImage = blurredImage
    }

    static func fallback(dark: Bool) -> DetailArtworkAssets {
        // Warm paper / warm charcoal, matching Theme.Mono.
        return dark
            ? DetailArtworkAssets(red: 0.07, green: 0.07, blue: 0.07, isDark: true, blurredImage: nil)
            : DetailArtworkAssets(red: 0.969, green: 0.961, blue: 0.949, isDark: false, blurredImage: nil)
    }

    var background: Color { Color(.sRGB, red: red, green: green, blue: blue, opacity: 1) }
}

actor DetailArtworkProvider {
    static let shared = DetailArtworkProvider()
    private let context = CIContext(options: [.cacheIntermediates: false])
    private let colorSpace = CGColorSpace(name: CGColorSpace.sRGB)!
    private final class Box: NSObject {
        let assets: DetailArtworkAssets
        init(_ assets: DetailArtworkAssets) { self.assets = assets }
    }
    private let cache: NSCache<NSURL, Box> = {
        let cache = NSCache<NSURL, Box>()
        cache.countLimit = 80
        cache.totalCostLimit = 12 * 1_024 * 1_024
        return cache
    }()

    /// URLs whose artwork failed to load/decode, with the failure
    /// time: a bad cover must not be refetched on every appearance
    /// of the page. Retried after 15 minutes.
    private var failures: [URL: Date] = [:]

    func cachedAssets(for url: URL) -> DetailArtworkAssets? {
        cache.object(forKey: url as NSURL)?.assets
    }

    func assets(for url: URL) async -> DetailArtworkAssets? {
        if let cached = cache.object(forKey: url as NSURL) { return cached.assets }
        if let failedAt = failures[url], Date().timeIntervalSince(failedAt) < 900 {
            return nil
        }
        do {
            var requestURL = url
            if url.host?.hasSuffix(".music.126.net") == true,
               var components = URLComponents(url: url, resolvingAgainstBaseURL: false) {
                var items = components.queryItems ?? []
                items.removeAll { $0.name.caseInsensitiveCompare("param") == .orderedSame }
                items.append(URLQueryItem(name: "param", value: "160y160"))
                components.queryItems = items
                requestURL = components.url ?? url
            }
            // Cap the download itself: data(from:) landed the
            // whole body in memory before the bounded decode
            // below ever ran, so a multi-megabyte "cover" was
            // fully buffered for a 160px wash.
            let outcome = await CappedImageDownload.fetch(
                URLRequest(url: requestURL),
                configuration: .ephemeral, limit: 8 * 1024 * 1024)
            try Task.checkCancellation()
            guard case .success(let data, _) = outcome else {
                recordFailure(url)
                return nil
            }
            // Decode bounded to the size actually used (160px):
            // non-CDN covers can be multi-megapixel originals, and
            // CIImage(data:) would decode them at full size on iOS
            // before the scale below ever runs.
            guard var image = Self.boundedImage(data: data, maxPixelSize: 160) else {
                recordFailure(url)
                return nil
            }
            let dimension = max(image.extent.width, image.extent.height)
            if dimension > 160 {
                let scale = CIFilter.lanczosScaleTransform()
                scale.inputImage = image
                scale.scale = Float(160 / dimension)
                scale.aspectRatio = 1
                image = scale.outputImage ?? image
            }
            let average = CIFilter.areaAverage()
            average.inputImage = image
            average.extent = image.extent
            var pixel = [UInt8](repeating: 0, count: 4)
            guard let averageImage = average.outputImage else { return nil }
            context.render(averageImage, toBitmap: &pixel, rowBytes: 4,
                           bounds: CGRect(x: 0, y: 0, width: 1, height: 1),
                           format: .RGBA8, colorSpace: colorSpace)
            let red = Double(pixel[0]) / 255
            let green = Double(pixel[1]) / 255
            let blue = Double(pixel[2]) / 255
            let isDark = red * 0.2126 + green * 0.7152 + blue * 0.0722 < 0.52
            // Faint artwork wash on the mono canvas, not a colour theme.
            let sourceWeight = isDark ? 0.18 : 0.12
            let neutral = isDark ? 0.07 * 0.82 : 0.96 * 0.88
            let blur = CIFilter.gaussianBlur()
            blur.inputImage = image.clampedToExtent()
            blur.radius = 18
            let blurred = blur.outputImage.flatMap {
                context.createCGImage($0.cropped(to: image.extent.integral), from: image.extent.integral,
                                      format: .RGBA8, colorSpace: colorSpace)
            }
            let assets = DetailArtworkAssets(red: red * sourceWeight + neutral,
                                                   green: green * sourceWeight + neutral,
                                                   blue: blue * sourceWeight + neutral,
                                                   isDark: isDark, blurredImage: blurred)
            failures[url] = nil
            cache.setObject(Box(assets), forKey: url as NSURL,
                            cost: blurred.map { $0.width * $0.height * 4 } ?? 0)
            return assets
        } catch {
            if !Task.isCancelled { recordFailure(url) }
            return nil
        }
    }

    private func recordFailure(_ url: URL) {
        // The failure table grew without bound over a long
        // session of distinct bad covers.
        if failures.count >= 256 {
            failures = failures.filter { Date().timeIntervalSince($0.value) < 900 }
            if failures.count >= 256 { failures.removeAll() }
        }
        failures[url] = Date()
    }

    /// Thumbnail-decode image bytes with a hard pixel bound, or nil
    /// when the bytes are not a decodable image.
    private static func boundedImage(data: Data, maxPixelSize: Int) -> CIImage? {
        guard let source = CGImageSourceCreateWithData(
                data as CFData, [kCGImageSourceShouldCache: false] as CFDictionary),
              let bitmap = CGImageSourceCreateThumbnailAtIndex(source, 0, [
                kCGImageSourceCreateThumbnailFromImageAlways: true,
                kCGImageSourceCreateThumbnailWithTransform: true,
                kCGImageSourceThumbnailMaxPixelSize: maxPixelSize,
                kCGImageSourceShouldCacheImmediately: true,
              ] as CFDictionary) else { return nil }
        return CIImage(cgImage: bitmap)
    }
}

struct DetailArtworkBackground: ViewModifier {
    let artworkURL: String?
    var enabled = true
    @Environment(\.colorScheme) private var systemScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var assets: DetailArtworkAssets?
    @State private var backgroundID = 0
    @State private var foregroundScheme: ColorScheme?

    private var palette: DetailArtworkAssets {
        assets ?? .fallback(dark: systemScheme == .dark)
    }

    var phoneLayout = PhonePageLayout()
    private var usesArtworkBackground: Bool {
        enabled && phoneLayout.isEnabled
    }

    func body(content: Content) -> some View {
        content
            .background {
                if usesArtworkBackground {
                    GeometryReader { geometry in
                        ZStack {
                            // Keep the base opaque while complete background layers dissolve.
                            DetailArtworkAssets.fallback(dark: systemScheme == .dark).background
                            artworkLayer(palette, size: geometry.size)
                                .id(backgroundID)
                                // Keep outgoing layers opaque until the incoming layer
                                // covers them, avoiding a gray dip halfway through a dissolve.
                                .transition(reduceMotion ? .identity : .asymmetric(
                                    insertion: .opacity,
                                    removal: .opacity.animation(.linear(duration: 0.001).delay(0.55))))
                                .zIndex(Double(backgroundID))
                        }
                        .frame(width: geometry.size.width, height: geometry.size.height)
                        .clipped()
                    }
                    .ignoresSafeArea().accessibilityHidden(true)
                } else {
                    Theme.Mono.background(systemScheme)
                }
            }
            .preference(key: AppPageBackgroundKey.self,
                        value: usesArtworkBackground ? palette.background : nil)
            .environment(\.colorScheme, usesArtworkBackground ? (foregroundScheme ?? systemScheme) : systemScheme)
            #if os(iOS) || os(tvOS)
            #if !os(tvOS)
            .toolbarColorScheme(usesArtworkBackground ? (foregroundScheme ?? systemScheme) : systemScheme, for: .navigationBar, .tabBar)
            #endif
            #endif
            .task(id: "\(artworkURL ?? ""):\(usesArtworkBackground)") {
                guard usesArtworkBackground,
                      let url = artworkURL.flatMap(URL.init(string:)) else { return }
                let provider = DetailArtworkProvider.shared
                let cached = await provider.cachedAssets(for: url)
                let loaded: DetailArtworkAssets?
                if let cached { loaded = cached }
                else { loaded = await provider.assets(for: url) }
                guard !Task.isCancelled, let loaded else { return }
                // A cache hit on first presentation needs no delayed reveal.
                let duration = assets == nil ? 0.4 : 0.55
                let animation: Animation? = reduceMotion || (assets == nil && cached != nil)
                    // Gentle onset followed by a longer settling phase, without
                    // the pronounced middle acceleration of the standard easeInOut.
                    ? nil : .timingCurve(0.25, 0, 0.2, 1, duration: duration)
                withAnimation(animation) {
                    assets = loaded
                    backgroundID += 1
                }
                var transaction = Transaction(animation: nil)
                transaction.disablesAnimations = true
                withTransaction(transaction) {
                    foregroundScheme = loaded.isDark ? .dark : .light
                }
            }
    }

    private func artworkLayer(_ palette: DetailArtworkAssets, size: CGSize) -> some View {
        ZStack {
            palette.background
            if let image = palette.blurredImage {
                Image(decorative: image, scale: 1)
                    .resizable().scaledToFill()
                    .frame(width: size.width, height: size.height)
                    .opacity(0.10)
            }
            LinearGradient(colors: palette.isDark
                ? [.black.opacity(0.08), .black.opacity(0.24), .black.opacity(0.40)]
                : [.white.opacity(0.06), .white.opacity(0.16), .white.opacity(0.30)],
                startPoint: .top, endPoint: .bottom)
        }
        .frame(width: size.width, height: size.height)
        .clipped()
    }
}
