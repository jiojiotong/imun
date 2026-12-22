import SwiftUI

extension View {
    /// tvOS has no pointer hover; focus is the highlight. `hoverEffect`
    /// is the system focus lift on tvOS, so plain-style buttons and
    /// navigation links get a visible focused state without changing
    /// the iOS/macOS appearance (where this is a no-op).
    @ViewBuilder
    func tvFocusLift() -> some View {
        #if os(tvOS)
        hoverEffect(.lift)
        #else
        self
        #endif
    }
}

#if os(tvOS)
/// Slider replacement for tvOS, which has no `Slider`: a focusable
/// minus/plus pair around a monochrome level bar. Each press moves
/// one step; the buttons are the focus stops, so left/right remote
/// presses keep moving focus instead of being trapped by the control.
struct TVStepControl: View {
    @Binding var value: Double
    let range: ClosedRange<Double>
    let step: Double
    let accessibilityLabelText: String
    let valueText: String

    private var fraction: Double {
        let span = range.upperBound - range.lowerBound
        guard span > 0, value.isFinite else { return 0 }
        return min(1, max(0, (value - range.lowerBound) / span))
    }

    var body: some View {
        HStack(spacing: 16) {
            stepButton(systemImage: "minus", label: "减小") {
                value = max(range.lowerBound, value - step)
            }
            .disabled(value <= range.lowerBound)

            GeometryReader { geometry in
                ZStack(alignment: .leading) {
                    Capsule().fill(Color.primary.opacity(0.16))
                    Capsule().fill(Color.primary)
                        .frame(width: max(6, geometry.size.width * fraction))
                }
            }
            .frame(height: 6)

            stepButton(systemImage: "plus", label: "增大") {
                value = min(range.upperBound, value + step)
            }
            .disabled(value >= range.upperBound)
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel(accessibilityLabelText)
        .accessibilityValue(valueText)
    }

    private func stepButton(systemImage: String, label: String,
                            action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: systemImage)
                .font(.system(size: 17, weight: .semibold))
                .frame(width: 52, height: 52)
                .background(Circle().fill(Color.primary.opacity(0.10)))
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityLabel(label)
    }
}
#endif

#if os(iOS) || os(tvOS)
import UIKit

extension UIDevice {
    /// Layout decisions written for the iPad's regular-width floating
    /// sidebar also describe the TV: 1920pt wide, sidebar overlay,
    /// docked player bar. Phone-specific checks stay `.phone`.
    var isPadOrTV: Bool {
        userInterfaceIdiom == .pad || userInterfaceIdiom == .tv
    }
}
#endif
