"""Compare the portable numeric endpoints to Python's independent IP and wire codecs."""

import ipaddress
import random
import re
import shutil
import struct
import tempfile
import unittest

from tools.checks.fuzz_differential import execute


SOURCE = '''
import "core:net_address"

fn address(input: []u8) {
    let value = net_address.parse_ipv4(input) catch |why| {
        print(error_name(why))
        return
    }
    let octets = value.octets
    print(octets[0], octets[1], octets[2], octets[3])
}

fn endpoint_value(value: net_address.IPv4Endpoint) {
    let octets = value.address.octets
    let encoded = net_address.encode_ipv4_endpoint(value)
    print(octets[0], octets[1], octets[2], octets[3], value.port,
          encoded[0], encoded[1], encoded[2], encoded[3], encoded[4], encoded[5])
}

fn endpoint(input: []u8) {
    let value = net_address.parse_ipv4_endpoint(input) catch |why| {
        print(error_name(why))
        return
    }
    endpoint_value(value)
}

fn decode(input: []u8) {
    let value = net_address.decode_ipv4_endpoint(input) catch |why| {
        print(error_name(why))
        return
    }
    endpoint_value(value)
}

fn ipv6(input: []u8) {
    let value = net_address.parse_ipv6_endpoint(input) catch |why| {
        print(error_name(why))
        return
    }
    let wire = net_address.encode_ipv6_endpoint(value)
    print(wire[0], wire[1], wire[2], wire[3], wire[4], wire[5], wire[6], wire[7], wire[8],
          wire[9], wire[10], wire[11], wire[12], wire[13], wire[14], wire[15], wire[16], wire[17])
}

fn main() {
'''


def oracle_address(raw):
    try:
        return ipaddress.IPv4Address(raw.decode("ascii")).packed
    except (UnicodeDecodeError, ipaddress.AddressValueError):
        return None


def endpoint_line(address, port):
    wire = struct.pack(">4sH", address, port)
    return " ".join(map(str, (*address, port, *wire)))


def oracle(kind, raw):
    if kind == "ipv6":
        address_text, port = raw[1:].split(b"]:")
        try:
            packed = ipaddress.IPv6Address(address_text.decode("ascii")).packed
        except ipaddress.AddressValueError:
            return "Error.InvalidAddress"
        return " ".join(map(str, struct.pack(">16sH", packed, int(port))))
    if kind == "address":
        address = oracle_address(raw)
        return "Error.InvalidAddress" if address is None else " ".join(map(str, address))
    if kind == "endpoint":
        address_text, separator, port_text = raw.partition(b":")
        if not separator:
            return "Error.InvalidEndpoint"
        address = oracle_address(address_text)
        if address is None:
            return "Error.InvalidAddress"
        if not re.fullmatch(rb"(0|[1-9][0-9]{0,4})", port_text):
            return "Error.InvalidPort"
        port = int(port_text)
        if port > 65535:
            return "Error.InvalidPort"
        return endpoint_line(address, port)
    if len(raw) != struct.calcsize(">4sH"):
        return "Error.InvalidEncoding"
    address, port = struct.unpack(">4sH", raw)
    return endpoint_line(address, port)


def cases():
    rng = random.Random(238)
    addresses = [
        b"0.0.0.0", b"255.255.255.255", b"127.0.0.1",
        b"1.2.3.4", b"128.0.255.1", b"192.0.2.1",
    ]
    addresses += [
        str(ipaddress.IPv4Address(rng.getrandbits(32))).encode("ascii")
        for _ in range(48)
    ]
    for index, address in enumerate(addresses):
        yield "address", address
        ports = (rng.randrange(65536),)
        if index < 6:
            ports += (0, 1, 255, 256, 32767, 32768, 65534, 65535)
        for port in ports:
            yield "endpoint", address + b":" + str(port).encode("ascii")

        # Mutate both valid addresses and endpoints, including raw non-text
        # bytes. The oracle decides whether each mutation remains valid.
        for kind, original in (
            ("address", address), ("endpoint", address + b":8080")
        ):
            at = rng.randrange(len(original) + 1)
            byte = bytes([rng.choice(b".:+-0 \x00\xff")])
            yield kind, original[:at] + byte + original[at:]
            if at < len(original):
                yield kind, original[:at] + original[at + 1:]

    for raw in (
        b"", b"1.2.3", b"1.2.3.4.5", b"000.2.3.4", b"1.2.3.256",
        b"1.2.3.4\n", b"1.2.3.\xff", b"1.2.3.999999999999999999999",
    ):
        yield "address", raw
    for raw in (
        b"", b"127.0.0.1", b":80", b":", b"127.0.0.1:",
        b"127.0.0.1:000", b"127.0.0.1:65536", b"127.0.0.1:99999999999999",
        b"127.0.0.1:+80", b"127.0.0.1:80:90", b"127.0.0.1:80\x00",
        b"localhost:80", b"[::1]:80",
    ):
        yield "endpoint", raw
    yield "decode", bytes(6)
    yield "decode", b"\xff" * 6
    for _ in range(64):
        yield "decode", rng.randbytes(6)
    for length in range(13):
        if length != 6:
            yield "decode", rng.randbytes(length)


    for index in range(24):
        address = ipaddress.IPv6Address(rng.getrandbits(128) >> (16 * (index % 9)))
        port = rng.randrange(65536)
        for text in (address.compressed, address.exploded.upper(), address.compressed + ":"):
            yield "ipv6", f"[{text}]:{port}".encode("ascii")
        tail = ipaddress.IPv4Address(rng.getrandbits(32))
        yield "ipv6", f"[::ffff:{tail}]:{port}".encode("ascii")


def literal(raw):
    if not raw:
        return '""'
    return f"[{len(raw)}]u8 {{ {', '.join(map(str, raw))} }}"


FORMAT_SOURCE = """
import "core:net_address"

fn endpoint_roundtrip(raw: []u8, expected: []u8) -> net_address.Error!bool {
    let value = try net_address.decode_endpoint(raw)
    let parsed = try net_address.parse_endpoint(expected)
    if value != parsed { return false }
    mut wire = [18]u8 { repeat 0 }
    let count = try net_address.encode_endpoint(parsed, mut wire)
    if wire[0..count] != raw { return false }
    mut text = [47]u8 { repeat 0 }
    let n = try net_address.write_endpoint(value, mut text)
    return text[0..n] == expected
}

fn ipv4(raw: []u8, expected: []u8) -> net_address.Error!void {
    let value = try net_address.decode_ipv4_endpoint(raw)
    mut buf = [21]u8 { repeat 0 }
    let n = try net_address.write_ipv4_endpoint(value, mut buf)
    print(buf[0..n] == expected and try endpoint_roundtrip(raw, expected))
}

fn ipv6(raw: []u8, expected: []u8) -> net_address.Error!void {
    let value = try net_address.decode_ipv6_endpoint(raw)
    mut buf = [47]u8 { repeat 0 }
    let n = try net_address.write_ipv6_endpoint(value, mut buf)
    print(buf[0..n] == expected and try endpoint_roundtrip(raw, expected))
}

fn main() -> net_address.Error!void {
"""


def format_cases():
    rng = random.Random(245)
    for _ in range(32):
        address = ipaddress.IPv4Address(rng.getrandbits(32))
        port = rng.randrange(65536)
        wire = address.packed + struct.pack(">H", port)
        yield "ipv4", wire, f"{address}:{port}"
        # Python versions differ on mapped IPv6 spelling. Request a dotted tail explicitly.
        yield "ipv6", bytes(10) + b"\xff\xff" + wire, f"[::ffff:{address}]:{port}"
    # Cover every placement of zero groups, including equal-length runs.
    for mask in range(256):
        words = [rng.randrange(1, 65536) if mask & (1 << i) else 0 for i in range(8)]
        address = ipaddress.IPv6Address(struct.pack(">8H", *words))
        port = rng.randrange(65536)
        yield "ipv6", address.packed + struct.pack(">H", port), f"[{address.compressed}]:{port}"


PREFIX_SOURCE = """
import "core:net_address"

fn check(input: []u8, base: []u8, member: []u8, outside: []u8, canonical: []u8) -> net_address.Error!void {
    let range = try net_address.parse_prefix(input)
    let network = try net_address.parse_address(base)
    let hit = try net_address.parse_address(member)
    let miss = try net_address.parse_address(outside)
    mut buf = [43]u8 { repeat 0 }
    let n = try net_address.write_prefix(range, mut buf)
    print(range.network == network and buf[0..n] == canonical and
          net_address.contains(range, hit) and !net_address.contains(range, miss))
}

fn main() -> net_address.Error!void {
"""


def prefix_cases():
    rng = random.Random(250)
    for address_type, width, other in ((ipaddress.IPv4Address, 32, "::"), (ipaddress.IPv6Address, 128, "0.0.0.0")):
        for length in range(width + 1):
            address = address_type(rng.getrandbits(width))
            raw = f"{address}/{length}"
            network = ipaddress.ip_network(raw, strict=False)
            # Flip the final network bit. Only a different family is outside /0.
            miss = address_type(int(address) ^ (1 << (width - length))) if length else other
            yield raw, network.network_address, network.broadcast_address, miss, network.with_prefixlen


@unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
class NetAddressDifferentialTests(unittest.TestCase):
    def test_prefixes_against_python_for_every_length(self):
        inputs = list(prefix_cases())
        batch_size = 14
        for start in range(0, len(inputs), batch_size):
            batch = inputs[start:start + batch_size]
            source = PREFIX_SOURCE + "".join(
                f'    try check("{raw}", "{base}", "{hit}", "{miss}", "{canonical}")\n'
                for raw, base, hit, miss, canonical in batch
            ) + "}\n"
            with tempfile.TemporaryDirectory(prefix="net-prefix-") as directory:
                results = execute(source, directory)
            self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
            for backend, result in results.items():
                with self.subTest(backend=backend, start=start):
                    self.assertEqual(result["status"], "exit:0", result)
                    for case, got in zip(batch, result["output"].splitlines(), strict=True):
                        self.assertEqual(got, b"true", case)

    def test_canonical_endpoint_spelling_against_python(self):
        inputs = list(format_cases())
        # Exercise both codecs per input within the interpreter's execution budget.
        batch_size = 24
        for start in range(0, len(inputs), batch_size):
            batch = inputs[start:start + batch_size]
            source = FORMAT_SOURCE + "".join(
                f'    try {kind}({literal(raw)}, "{expected}")\n' for kind, raw, expected in batch
            ) + "}\n"
            with tempfile.TemporaryDirectory(prefix="net-format-") as directory:
                results = execute(source, directory)
            self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
            for backend, result in results.items():
                with self.subTest(backend=backend, start=start):
                    self.assertEqual(result["status"], "exit:0", result)
                    lines = result["output"].splitlines()
                    for case, got in zip(batch, lines, strict=True):
                        self.assertEqual(got, b"true", case)

    def test_numeric_addresses_and_wire_bytes_against_python(self):
        inputs = list(cases())
        # Keep each program comfortably within the interpreter's execution budget.
        for start in range(0, len(inputs), 64):
            batch = inputs[start:start + 64]
            source = SOURCE + "".join(
                f"    {kind}({literal(raw)})\n" for kind, raw in batch
            ) + "}\n"
            with tempfile.TemporaryDirectory(prefix="net-address-") as directory:
                results = execute(source, directory)

            self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
            expected = [oracle(kind, raw) for kind, raw in batch]
            for backend, result in results.items():
                with self.subTest(backend=backend, start=start):
                    self.assertEqual(result["status"], "exit:0", result)
                    lines = result["output"].decode("ascii").splitlines()
                    self.assertEqual(len(lines), len(batch))
                    for (kind, raw), want, got in zip(batch, expected, lines, strict=True):
                        with self.subTest(kind=kind, raw=raw):
                            self.assertEqual(got, want)


if __name__ == "__main__":
    unittest.main()
