#if os(iOS) || os(tvOS) || CODA_STREAMING_TESTS
//
//  Created by Dimitrios Chatzieleftheriou on 4/03/2024.
//  Copyright © 2024 Decimal. All rights reserved.
//

import Foundation

// Struct representing a buffer for handling binary data
struct ByteBuffer {
    // Custom errors for ByteBuffer
    enum Error: Swift.Error {
        case eof // End of file
        case parse // Parsing error
    }

    // Data storage for the buffer
    private(set) var storage = Data()

    // Current offset in the buffer
    var offset: Int = 0

    // Calculated property for the number of bytes available for reading
    var bytesAvailable: Int {
        storage.count - offset
    }

    // Calculated property for the length of the buffer
    var length: Int {
        get {
            storage.count
        }
        set {
            let newValue = max(newValue, 0)
            switch true {
            case storage.count < newValue:
                storage.append(Data(count: newValue - storage.count))
            case newValue < storage.count:
                storage = storage.subdata(in: 0 ..< newValue)
            default:
                break
            }
        }
    }

    // Subscript for accessing individual bytes in the buffer
    subscript(i: Int) -> UInt8 {
        get { storage[i] }
        set { storage[i] = newValue }
    }

    // Initialize the buffer with given data
    init(data: Data) {
        storage = data
        offset = 0
    }

    // Initialize the buffer with a specified size, filling it with zeros
    init(size: Int) {
        storage = Data(repeating: 0x00, count: max(size, 0))
        offset = 0
    }

    // Clear the buffer (reset offset to zero)
    @discardableResult
    mutating func clear() -> Self {
        offset = 0
        return self
    }

    // Rewind the buffer (reset offset to zero)
    mutating func rewind() {
        offset = 0
    }

    // Read a specified number of bytes from the buffer
    mutating func readBytes(_ length: Int) throws -> Data {
        guard length >= 0, offset >= 0, length <= bytesAvailable else {
            throw ByteBuffer.Error.eof
        }
        offset += length
        return storage.subdata(in: offset - length ..< offset)
    }

    // Write data into the buffer
    @discardableResult
    mutating func writeBytes(_ value: Data) -> Self {
        if offset < 0 { offset = 0 }
        if offset >= storage.count {
            if offset > storage.count {
                storage.append(Data(count: offset - storage.count))
            }
            storage.append(value)
            offset = storage.count
            return self
        }
        // Overwrite what fits in the remaining space, append the
        // rest. The old length was min(storage.count, value.count)
        // — not the remaining space — so a write near the end
        // silently dropped its tail.
        let remaining = storage.count - offset
        let overwrite = min(remaining, value.count)
        storage[offset ..< offset + overwrite] = value[0 ..< overwrite]
        if value.count > overwrite {
            storage.append(value[overwrite ..< value.count])
        }
        offset += value.count
        return self
    }

    // Write integer value into the buffer
    @discardableResult
    mutating func put<T: FixedWidthInteger>(_ value: T) -> ByteBuffer {
        // getInteger reads big-endian; put wrote native order, so
        // a put/get round trip byte-swapped on little-endian.
        writeBytes(value.bigEndian.data)
    }

    // Write float value into the buffer
    @discardableResult
    mutating func put(_ value: Float) -> ByteBuffer {
        writeBytes(Data(value.data.reversed()))
    }

    // Write double value into the buffer
    @discardableResult
    mutating func put(_ value: Double) -> ByteBuffer {
        writeBytes(Data(value.data.reversed()))
    }

    // Read an integer value from the buffer
    mutating func getInteger<T: FixedWidthInteger>() throws -> T {
        let sizeOfInteger = MemoryLayout<T>.size
        guard offset >= 0, sizeOfInteger <= bytesAvailable else {
            throw ByteBuffer.Error.eof
        }
        offset += sizeOfInteger
        return T(data: storage[offset - sizeOfInteger ..< offset]).bigEndian
    }

    // Read an integer value from a specific index in the buffer
    func getInteger<T: FixedWidthInteger>(_ index: Int) throws -> T {
        let sizeOfInteger = MemoryLayout<T>.size
        guard index >= 0, sizeOfInteger <= length - index else {
            throw ByteBuffer.Error.eof
        }
        return T(data: storage[index ..< index + sizeOfInteger]).bigEndian
    }

    // Read a float value from the buffer
    mutating func getFloat() throws -> Float {
        let sizeOfFloat = MemoryLayout<UInt32>.size
        guard offset >= 0, sizeOfFloat <= bytesAvailable else {
            throw ByteBuffer.Error.eof
        }
        offset += sizeOfFloat
        return Float(data: Data(storage.subdata(in: offset - sizeOfFloat ..< offset).reversed()))
    }

    // Read a double value from the buffer
    mutating func getDouble() throws -> Double {
        let sizeOfDouble = MemoryLayout<UInt64>.size
        guard offset >= 0, sizeOfDouble <= bytesAvailable else {
            throw ByteBuffer.Error.eof
        }
        offset += sizeOfDouble
        return Double(data: Data(storage.subdata(in: offset - sizeOfDouble ..< offset).reversed()))
    }
}

// Extension to provide conformance to ExpressibleByIntegerLiteral for easy conversion between integers and Data
extension ExpressibleByIntegerLiteral {
    // Convert integer to Data
    var data: Data {
        return withUnsafePointer(to: self) { pointer in
            Data(bytes: pointer, count: MemoryLayout<Self>.size)
        }
    }

    // Initialize from Data (native byte order, zero-padded on the
    // left when short). Byte-wise: the old version force-unwrapped
    // baseAddress and read through an assumingMemoryBound pointer
    // that Data does not guarantee is aligned for Self.
    init(data: Data) {
        var value: Self = 0
        let bytes = [UInt8](data.suffix(MemoryLayout<Self>.size))
        withUnsafeMutableBytes(of: &value) { raw in
            for (index, byte) in bytes.enumerated() {
                raw[raw.count - bytes.count + index] = byte
            }
        }
        self = value
    }

    // Initialize from Data slice
    init(data: Slice<Data>) {
        self.init(data: Data(data))
    }
}
#endif
