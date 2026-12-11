import SwiftUI

enum LiquidGlassChrome {
    /// True when running on macOS 26+ (Tahoe); SDK may be newer than runtime.
    static var isRuntimeAvailable: Bool {
        ProcessInfo.processInfo.operatingSystemVersion.majorVersion >= 26
    }
}

/// Card background for settings and menubar surfaces.
///
/// Settings content cards (Home, Preferences, Integrations) always use the
/// solid token chrome. On macOS 26, applying `.glassEffect` to large content
/// cards full of controls inside the settings `ScrollView` left the cards
/// drawn as empty glass panes with none of their content visible. Liquid
/// Glass belongs on small chrome-layer surfaces, so it is opt-in via `glass`.
struct NetllmCardChrome: ViewModifier {
    var cornerRadius: CGFloat = DesignTokens.cornerRadius
    var glass: Bool = false

    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
        #if LIQUID_GLASS_SDK
        if glass, #available(macOS 26.0, *), LiquidGlassChrome.isRuntimeAvailable {
            content
                .glassEffect(.regular, in: shape)
        } else {
            fallbackChrome(content: content, shape: shape)
        }
        #else
        fallbackChrome(content: content, shape: shape)
        #endif
    }

    private func fallbackChrome(content: Content, shape: RoundedRectangle) -> some View {
        content
            .background(DesignTokens.card)
            .clipShape(shape)
            .overlay(shape.strokeBorder(DesignTokens.cardStroke(), lineWidth: 1))
    }
}

extension View {
    func netllmCardChrome(
        cornerRadius: CGFloat = DesignTokens.cornerRadius,
        glass: Bool = false
    ) -> some View {
        modifier(NetllmCardChrome(cornerRadius: cornerRadius, glass: glass))
    }
}
