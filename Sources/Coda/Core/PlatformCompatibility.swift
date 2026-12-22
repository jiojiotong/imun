#if os(macOS)
import AppKit
import SwiftUI

public typealias PlatformImage = NSImage
public typealias PlatformColor = NSColor
public typealias PlatformView = NSView
public typealias PlatformFont = NSFont
public typealias PlatformViewRepresentable = NSViewRepresentable

public extension Image {
    init(platformImage: PlatformImage) {
        self.init(nsImage: platformImage)
    }
}

public extension PlatformImage {
    /// Renders the image into a circle of the given point diameter.
    func circularCropped(diameter: CGFloat) -> PlatformImage {
        guard diameter > 0, diameter.isFinite, size.width > 0, size.height > 0 else { return self }
        let target = NSImage(size: NSSize(width: diameter, height: diameter))
        target.lockFocus()
        let rect = NSRect(x: 0, y: 0, width: diameter, height: diameter)
        NSBezierPath(ovalIn: rect).addClip()
        let sourceAspect = size.width / max(size.height, 1)
        var drawRect = rect
        if sourceAspect > 1 {
            drawRect.size.width = diameter * sourceAspect
            drawRect.origin.x = -(drawRect.width - diameter) / 2
        } else if sourceAspect < 1 {
            drawRect.size.height = diameter / sourceAspect
            drawRect.origin.y = -(drawRect.height - diameter) / 2
        }
        draw(in: drawRect, from: .zero, operation: .sourceOver, fraction: 1)
        target.unlockFocus()
        return target
    }

    var cgImageRef: CGImage? {
        var rect = NSRect(origin: .zero, size: size)
        return cgImage(forProposedRect: &rect, context: nil, hints: nil)
    }
}

public enum Platform {
    public static var isReduceMotionEnabled: Bool {
        NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
    }

    public static var pasteboardString: String? { NSPasteboard.general.string(forType: .string) }

    public static func copyToPasteboard(string: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(string, forType: .string)
    }

    public static var windowBackgroundColor: Color {
        Color(nsColor: .windowBackgroundColor)
    }
}

#elseif os(iOS) || os(tvOS)
import UIKit
import SwiftUI

public typealias PlatformImage = UIImage
public typealias PlatformColor = UIColor
public typealias PlatformView = UIView
public typealias PlatformFont = UIFont
public typealias PlatformViewRepresentable = UIViewRepresentable

public extension Image {
    init(platformImage: PlatformImage) {
        self.init(uiImage: platformImage)
    }
}

public extension PlatformImage {
    /// Renders the image into a circle of the given point diameter.
    func circularCropped(diameter: CGFloat) -> PlatformImage {
        guard diameter > 0, diameter.isFinite, self.size.width > 0, self.size.height > 0 else { return self }
        let size = CGSize(width: diameter, height: diameter)
        let renderer = UIGraphicsImageRenderer(size: size)
        return renderer.image { _ in
            let rect = CGRect(origin: .zero, size: size)
            UIBezierPath(ovalIn: rect).addClip()
            let sourceAspect = self.size.width / max(self.size.height, 1)
            var drawRect = rect
            if sourceAspect > 1 {
                drawRect.size.width = diameter * sourceAspect
                drawRect.origin.x = -(drawRect.width - diameter) / 2
            } else if sourceAspect < 1 {
                drawRect.size.height = diameter / sourceAspect
                drawRect.origin.y = -(drawRect.height - diameter) / 2
            }
            self.draw(in: drawRect)
        }
    }

    var cgImageRef: CGImage? {
        cgImage
    }
}

public enum Platform {
    public static var isReduceMotionEnabled: Bool {
        UIAccessibility.isReduceMotionEnabled
    }

    public static var pasteboardString: String? {
        #if os(tvOS)
        // tvOS has no pasteboard.
        return nil
        #else
        return UIPasteboard.general.string
        #endif
    }

    public static func copyToPasteboard(string: String) {
        #if !os(tvOS)
        UIPasteboard.general.string = string
        #endif
    }

    public static var windowBackgroundColor: Color {
        #if os(tvOS)
        // UIColor.systemBackground is unavailable on tvOS; match its
        // light/dark values with a dynamic colour instead.
        Color(uiColor: UIColor { traits in
            traits.userInterfaceStyle == .dark ? .black : .white
        })
        #else
        Color(uiColor: .systemBackground)
        #endif
    }
}
#endif

extension View {
    /// Suppress the system focus ring on a decorative button (e.g. the album
    /// artwork that opens the now-playing page / album). macOS 27 draws the
    /// blue focus ring on these far more eagerly, which read as a stray border
    /// on the artwork (#97). No-op on OS versions without the modifier.
    @ViewBuilder
    func noFocusRing() -> some View {
        if #available(macOS 14.0, iOS 17.0, tvOS 17.0, *) {
            focusEffectDisabled()
        } else {
            self
        }
    }
}
