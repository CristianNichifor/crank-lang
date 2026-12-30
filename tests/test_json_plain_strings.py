"""core:json decodes strings and compares keys without escapes in place, with the results and errors of the escape path."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CRANK = ROOT / "crank"

PROGRAM = r'''import "core:json"
import "core:option"

fn decoded(data: []u8, expected: []u8) -> json.Error!void {
    mut out = [8]u8 { repeat 255 }
    let size = try json.decode_string(data, mut out)
    assert_equal(size, expected.len)
    assert(out[0..size] == expected)
    for i in size..8 { assert_equal(out[i], 255) }
}

fn decode_failure(data: []u8, expected: json.Error) {
    mut out = [3]u8 { repeat 42 }
    let unused = json.decode_string(data, mut out) catch |why| {
        assert(why == expected)
        assert_equal(out, [3]u8 { repeat 42 })
        return
    }
    assert(false)
}

fn found(data: []u8, key: []u8, expected: []u8) -> json.Error!void {
    match try json.lookup(data, key) {
        option.Option.None { assert(false) }
        option.Option.Some(child) { assert(child.raw == expected) }
    }
}

fn missing(data: []u8, key: []u8) -> json.Error!void {
    match try json.lookup(data, key) {
        option.Option.None {}
        option.Option.Some(_) { assert(false) }
    }
}

fn lookup_failure(data: []u8, key: []u8, expected: json.Error) {
    let unused = json.lookup(data, key) catch |why| {
        assert(why == expected)
        return
    }
    assert(false)
}

test "a string without escapes decodes to the bytes between its quotes" {
    try decoded("\"plain\"", "plain")
    try decoded(" \t\"a b/c\"\n ", "a b/c")
    try decoded("\"\"", "")
    try decoded("\"12345678\"", "12345678")
    let quoted = [4]u8 { 34, 195, 169, 34 }
    let letter = [2]u8 { 195, 169 }
    try decoded(quoted, letter)
    assert_equal(live_allocations(), 0)
}

test "a string with escapes still decodes each one" {
    try decoded("\"a\\nb\"", "a\nb")
    try decoded("\"\\\\\"", "\\")
    try decoded("\"\\u0041\\\"\"", "A\"")
    try decoded("\"plain\\/\"", "plain/")
}

test "surrogate escapes pair up or fail, and an escaped result may fill the output" {
    let smile = [4]u8 { 240, 159, 152, 128 }
    try decoded("\"\\uD83D\\uDE00\"", smile)
    try decoded("\"1234567\\n\"", "1234567\n")
    decode_failure("\"\\uDC00\"", json.Error.InvalidUtf8)
    decode_failure("\"\\uD800\\u0041\"", json.Error.InvalidUtf8)
    decode_failure("\"\\uD800x\"", json.Error.InvalidUtf8)
    decode_failure("\"\\uDE00\\uD83D\"", json.Error.InvalidUtf8)
    try found("{\"\\uD83D\\uDE00\":1}", smile, "1")
    try found("{\"a\\\"\":1,\"a\":2}", "a", "2")
    try found("{\"a\\\"\":1,\"a\":2}", "a\"", "1")
    try found("{\"\\u0061x\":1,\"b\":2}", "b", "2")
}

test "decode failures keep their errors and leave the output alone" {
    decode_failure("\"abcd\"", json.Error.NoRoom)
    decode_failure("\"ab\\ncd\"", json.Error.NoRoom)
    decode_failure("\"abc", json.Error.InvalidSyntax)
    decode_failure("\"", json.Error.InvalidSyntax)
    decode_failure("\"a\nb\"", json.Error.InvalidSyntax)
    decode_failure("\"a\\x\"", json.Error.InvalidSyntax)
    decode_failure("\"a\\u12\"", json.Error.InvalidSyntax)
    decode_failure("\"a\" x", json.Error.InvalidSyntax)
    decode_failure("\"a\"\"b\"", json.Error.InvalidSyntax)
    decode_failure("", json.Error.InvalidSyntax)
    decode_failure("   ", json.Error.InvalidSyntax)
    decode_failure("[1]", json.Error.InvalidSyntax)
    decode_failure("nul", json.Error.InvalidSyntax)
    decode_failure("\"a\\uD800\"", json.Error.InvalidUtf8)
    let deep = [65]u8 { repeat 91 }
    decode_failure(deep, json.Error.NestingLimit)
}

test "invalid UTF-8 is reported before any syntax error" {
    let inside = [3]u8 { 34, 255, 34 }
    let after = [3]u8 { 34, 34, 255 }
    let open = [2]u8 { 34, 255 }
    let before = [2]u8 { 255, 34 }
    let array = [2]u8 { 91, 255 }
    decode_failure(inside, json.Error.InvalidUtf8)
    decode_failure(after, json.Error.InvalidUtf8)
    decode_failure(open, json.Error.InvalidUtf8)
    decode_failure(before, json.Error.InvalidUtf8)
    decode_failure(array, json.Error.InvalidUtf8)
}

test "lookup matches plain and escaped keys alike and keeps the first" {
    try found("{\"a\":1,\"a\":2}", "a", "1")
    try found("{\"\\u0061\":1,\"a\":2}", "a", "1")
    try found("{\"a\":1,\"\\u0061\":2}", "a", "1")
    try found("{\"ab\":1,\"ac\":2}", "ac", "2")
    try found("{\"b\":1,\"\\u0061\":2}", "a", "2")
    try found("{\"\":7}", "", "7")
    try found("{\"a\\\\\":1,\"a\":2}", "a\\", "1")
    try found("{\"a\\\\n\":1,\"an\":2}", "an", "2")
    try found(" { \"key\" : [ 1, \"key\" ] , \"z\":0 } ", "key", "[ 1, \"key\" ]")
    try missing("{}", "")
    try missing("{\"a\":7}", "")
    try missing("{\"\":7}", "a")
    try missing("{\"abc\":0}", "ab")
    try missing("{\"ab\":0}", "abc")
    try missing("{\"ab\":0}", "aB")
    try missing("{\"a\\\\n\":1}", "a\n")
    try missing("{\"nested\":{\"a\":1}}", "a")
    assert_equal(live_allocations(), 0)
}

test "lookup still rejects a malformed key it examines and a malformed document" {
    lookup_failure("{\"\\uD800\":1,\"a\":2}", "a", json.Error.InvalidUtf8)
    lookup_failure("{\"b\":0,\"\\uD800\":1,\"a\":2}", "a", json.Error.InvalidUtf8)
    try found("{\"a\":2,\"\\uD800\":1}", "a", "2")
    lookup_failure("{\"a\":1,}", "a", json.Error.InvalidSyntax)
    lookup_failure("{\"a\":1} x", "a", json.Error.InvalidSyntax)
    lookup_failure("{\"a\":1,\"b", "a", json.Error.InvalidSyntax)
    lookup_failure("{\"a\":1,\"b\\q\":2}", "a", json.Error.InvalidSyntax)
    let invalid = [1]u8 { 255 }
    lookup_failure("{\"a\":1}", invalid, json.Error.InvalidUtf8)
    lookup_failure("[1]", "a", json.Error.InvalidSyntax)
}
'''


class JsonPlainStringTests(unittest.TestCase):
    def test_plain_strings_and_keys_on_every_backend(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "json_plain.crk"
            source.write_text(PROGRAM)
            proc = subprocess.run([sys.executable, CRANK, "test", source, "--backend", "all"],
                                  cwd=ROOT, capture_output=True, text=True, timeout=600)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("7/7 tests passed"), 4, proc.stdout)

    def test_one_scan_reports_the_escape_to_both_callers(self):
        text = (ROOT / "core" / "json.crk").read_text(encoding="utf-8")
        self.assertEqual(text.count("fn string_scan("), 1)
        self.assertEqual(text.count("try string_scan("), 2)
        self.assertEqual(text.count("key_match(raw[at..key_end], key)"), 1)


if __name__ == "__main__":
    unittest.main()
