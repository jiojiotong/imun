import SwiftUI
import CodaCore

// tvOS app shell. Deliberately thinner than the iOS shell: no CarPlay scene
// delegate (tvOS has no CarPlay) and no background-URLSession app delegate
// (tvOS does not deliver background download events). All UI and playback
// live in CodaCore's IOSMainWindow, adapted for tvOS inside CodaCore.
@main
struct CodaTVApp: App {
    var body: some Scene {
        WindowGroup {
            IOSMainWindow()
        }
    }
}
