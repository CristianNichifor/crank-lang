"""A bounds-checked cursor over encoded Wasm: bytes, ranges and LEB128 integers."""


class WasmReader:
    def __init__(self, data):
        self.data = memoryview(data)
        self.pos = 0

    def __bool__(self):
        return self.pos < len(self.data)

    def take(self, length):
        end = self.pos + length
        if end > len(self.data):
            raise ValueError("truncated Wasm")
        value = self.data[self.pos:end]
        self.pos = end
        return value

    def byte(self):
        return self.take(1)[0]

    def leb(self, bits=32, *, signed=False):
        value = 0
        for shift in range(0, bits, 7):
            byte = self.byte()
            value |= (byte & 0x7f) << shift
            if not byte & 0x80:
                if signed and byte & 0x40:
                    value -= 1 << (shift + 7)
                bound = 1 << (bits - signed)
                if (-bound if signed else 0) <= value < bound:
                    return value
                break
        raise ValueError("invalid Wasm LEB integer")
