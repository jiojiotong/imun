#if os(iOS) || os(tvOS) || CODA_STREAMING_TESTS
//
//  Created by Dimitrios Chatzieleftheriou on 05/08/2020.
//  Copyright © 2020 Decimal. All rights reserved.
//

import Foundation

final class BufferContext {
    let sizeInBytes: UInt32
    let totalFrameCount: UInt32

    var frameStartIndex: UInt32 = 0
    var frameUsedCount: UInt32 = 0

    var end: UInt32 {
        guard totalFrameCount > 0 else { return 0 }
        // Wrapping add: start+used overflowed UInt32 near the cap.
        return (frameStartIndex &+ frameUsedCount) % totalFrameCount
    }

    init(sizeInBytes: UInt32, totalFrameCount: UInt32) {
        self.sizeInBytes = sizeInBytes
        self.totalFrameCount = totalFrameCount
    }

    func reset() {
        frameStartIndex = 0
        frameUsedCount = 0
    }
}
#endif
