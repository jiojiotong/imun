#if os(iOS) || os(tvOS) || CODA_STREAMING_TESTS
//
//  Created by Dimitrios Chatzieleftheriou on 13/11/2020.
//  Copyright © 2020 Decimal. All rights reserved.
//

import Foundation

/// An object that coordinates the retrying of a method (closure)
final class Retrier {
    private var interval: DispatchTimeInterval = .seconds(1)
    private var callback: (() -> Void)?

    private let maxInterval: Int
    private let timeoutTimer: DispatchTimerSource

    /// Initializes a new object with the given parameters
    /// - Parameters:
    ///   - interval: The Mach absolute time at which to execute the dispatch source's event handler.
    ///   - maxInterval: The maximum interval in which the internal timer will retry the callback.
    ///   - underlyingQueue: An optional `DispatchQueue` objects to be assigned on the timer.
    init(interval: DispatchTimeInterval, maxInterval: Int, underlyingQueue: DispatchQueue?) {
        self.interval = interval
        self.maxInterval = maxInterval
        timeoutTimer = DispatchTimerSource(queue: underlyingQueue)
    }

    /// Starts the process of retrying, this should be called each time the need for retry.
    ///
    /// Each time the timer fires the interval will increment
    /// itself by 1 with a maximum value of the given `maxInterval`
    ///
    /// - Parameter callback: The method to be executed when timer is fired.
    func retry(callback: @escaping () -> Void) {
        // After the timer fired its state stayed .activated, so a
        // second retry() was a no-op and the backoff chain died.
        // internalRetry re-arms from scratch either way.
        self.callback = callback
        internalRetry()
    }

    /// Cancels retrying
    func cancel() {
        interval = .seconds(1)
        callback = nil
        timeoutTimer.removeHandler()
        timeoutTimer.suspend()
    }

    // MARK: - Private

    private func internalRetry() {
        // Do not call cancel() here: it resets interval to 1s, so the
        // backoff never grew and a dead URL retried every second forever.
        timeoutTimer.removeHandler()
        timeoutTimer.suspend()
        timeoutTimer.schedule(interval: interval, repeats: false)
        timeoutTimer.add { [weak self] in
            self?.callback?()
        }
        timeoutTimer.activate()
        switch interval {
        case let .seconds(value):
            interval = .seconds(min(value + 1, max(maxInterval, 1)))
        default:
            interval = .seconds(1)
        }
    }
}
#endif
