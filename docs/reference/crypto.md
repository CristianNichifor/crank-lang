# Hashes, tags and derived keys (`libraries/crypto`)

**Experimental.** Nobody outside the project has reviewed this library, and its interface may
change. It works only in native builds for Linux on x86-64 and ARM64, over the OpenSSL 3 of the
system; it was tested with 3.0.13. The interpreter, Wasm, macOS and Windows refuse a program that
imports it, at the import (E212).

`libraries/crypto` is a library with C, not a part of `core:`. All cryptography in it is
OpenSSL's. It has no encryption, no signatures and no random keys: for a new key take bytes from
[`random.fill`](random.md#host-random-bytes).

## Set up

1. Install the package with the link name `libcrypto.so`: `libssl-dev` on Debian and Ubuntu.
   Without it a build stops with E824. A computer that only runs the program needs `libcrypto.so.3`.
2. Copy `libraries/crypto` of the Crank repository beside your project. An installed Crank does not have it.
3. Name it `crypto` in `crank.toml` (its modules import each other by this name) and accept its C:

```toml
[package]
name = "app"
allow-c = ["crypto"]
allow-unsafe = ["crypto"]

[collections]
crypto = "../crypto"
```

4. Run `crank lock`, then `crank build main.crk --target native`. With a `[permissions]` table, `crypto`
   needs `["extern", "unsafe"]`, and so does your own code, because what it calls counts for it too.

## Calls

| Call | Result |
| --- | --- |
| `sha256.digest(data)`, `sha512.digest(data)` | the hash, `[32]u8` or `[64]u8`; `data` may be empty |
| `sha256.start()` | a `sha256.Hash`, for data that comes in pieces; `sha512` has the same calls |
| `sha256.add(mut hash, piece)` | takes the next piece. How the data is cut makes no difference |
| `sha256.finish(move hash)` | ends it and returns the hash |
| `secret.from_bytes(bytes)` | a `secret.Key` with a copy of 1 to 65,536 bytes |
| `secret.check(given, expected)` | succeeds if both are the same bytes, else `Different`. `Empty` if one is empty |
| `hmac.make(ref key, data)` | the HMAC-SHA-256 tag, `[32]u8` |
| `hmac.check(ref key, data, tag)` | succeeds if `tag` is the whole tag of `data`, else `WrongTag` |
| `hkdf.derive(ref key, salt, label, size)` | a new `secret.Key` of `size` bytes, by HKDF-SHA-256 |
| `hkdf.derive_bytes(ref key, salt, label, mut out)` | the same bytes in your own slice |

Every call can fail, so each needs `try` or `catch`. The checks return `Error!void`, not a `bool`:
`try` stops at a wrong tag. A bare call does not compile (E151), nor does `let ok = hmac.check(..)` when nothing
reads `ok`. Never write `let _ = hmac.check(..)`: it ignores a wrong tag.

- `mem.Error.OutOfMemory`: the C heap has no room.
- `WrongVersion`: the libcrypto that was loaded is not version 3. Every call looks before it does
  anything else, except `secret.check`, which needs only one function that never changed.
- `LibraryFailed { code }`: OpenSSL failed. `openssl errstr` explains the code in hexadecimal. It can
  also mean that memory ran out inside OpenSSL. The code is 0 if OpenSSL gave none.

HKDF gives 1 to 8,160 bytes for one label (RFC 5869), else `BadLength`. The label is required, so
that two uses of a key get two keys: `NoLabel` if it is empty, `LabelTooLong` over 1,024 bytes, which is the most
that OpenSSL 3.0 takes. The salt may be empty and has at most 65,536 bytes. Salt comes before label; the
two exchanged give another key and no error. When `derive_bytes` fails inside OpenSSL, `out` is all zeros.

**A password is not a key.** People choose passwords that can be guessed, and these functions are fast. Do not make a key
from one, and do not store passwords with `sha256`, `hmac` or `hkdf`: that needs a slow password hash, which this library does not have.

## The checksum of a file, in pieces

```crk
import "core:fs"
import "core:host"
import "core:io"
import "crypto:sha256"

error Error { include fs.Error, include io.Error, include sha256.Error }

fn checksum(file: mut host.FileAccess) -> Error![32]u8 {
    mut hash = try sha256.start()
    mut block = [4096]u8 { repeat 0 }
    while true {
        let used = try fs.read(mut file, mut block)
        if used == 0 { break }
        try sha256.add(mut hash, block[0..used])
    }
    return try sha256.finish(move hash)
}

fn main(system: host.Host) -> Error!void {
    mut file = try fs.open_path(system.anywhere, "report.txt")
    defer fs.discard(move file)
    let digits = view("0123456789abcdef")
    mut text = [65]u8 { repeat '\n' }
    let sum = try checksum(mut file)
    for i in 0..sum.len {
        text[2 * i] = digits[(sum[i] >> 4) as usize]
        text[2 * i + 1] = digits[(sum[i] & 15) as usize]
    }
    with IO = host.stdio(system) { try io.write_all(text) }
}
```

## A signed cookie

The cookie is the tag, then the value. The label keeps this key apart from every other use of the same secret.

```crk
import "crypto:hkdf"
import "crypto:hmac"
import "crypto:secret"

error Error { include hkdf.Error, include hmac.Error, NoRoom, Damaged }

fn cookie_key(master: []u8) -> Error!secret.Key {
    let key = try secret.from_bytes(master)
    return try hkdf.derive(ref key, "", "session cookie v1", 32)
}

fn sign(key: ref secret.Key, value: []u8, out: mut []u8) -> Error!usize {
    if out.len < 32 or out.len - 32 < value.len { fail Error.NoRoom }
    let tag = try hmac.make(key, value)
    for i in 0..32 { out[i] = tag[i] }
    for i in 0..value.len { out[32 + i] = value[i] }
    return 32 + value.len
}

// The value of a cookie that was not changed.
fn open(key: ref secret.Key, cookie: []u8) -> Error![]u8 {
    if cookie.len < 32 { fail Error.Damaged }
    let value = cookie[32..cookie.len]
    try hmac.check(key, value, cookie[0..32])
    return value
}

fn main() -> Error!void {
    let key = try cookie_key("32 random bytes from a safe place")
    mut cookie = [64]u8 { repeat 0 }
    let size = try sign(ref key, "user=7", mut cookie)
    assert(try open(ref key, cookie[0..size]) == "user=7")
    cookie[size - 1] = '8'
    let value = open(ref key, cookie[0..size]) catch |why| {
        print("refused:", error_name(why))
        return
    }
    print(value.len)
}
```

Before it goes into an HTTP header the cookie needs an encoding without control bytes, such as hexadecimal.

## A webhook

The sender puts `sha256=` and the tag of the body, in hexadecimal, into a header. Check the bytes of
the body as they came, before anything parses them.

```crk
import "core:bytes"
import "crypto:hmac"
import "crypto:secret"

error Error { include hmac.Error, include secret.Error, BadHeader }

fn digit(byte: u8) -> Error!u8 {
    if byte >= '0' and byte <= '9' { return byte - '0' }
    if byte >= 'a' and byte <= 'f' { return byte - 'a' + 10 }
    fail Error.BadHeader
}

fn check(key: ref secret.Key, body: []u8, header: []u8) -> Error!void {
    if header.len != 71 or !bytes.starts_with(header, "sha256=") { fail Error.BadHeader }
    mut tag = [32]u8 { repeat 0 }
    for i in 0..32 { tag[i] = try digit(header[7 + 2 * i]) * 16 + try digit(header[8 + 2 * i]) }
    try hmac.check(key, body, tag)
}

fn main() -> Error!void {
    let key = try secret.from_bytes("It's a Secret to Everybody")
    let header = view("sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17")
    try check(ref key, "Hello, World!", header)
    print("accepted")
    check(ref key, "Hello, world!", header) catch |why| { print("refused:", error_name(why)) }
}
```

## Keys in memory

- The bytes of a `Key` are in one block of the C heap. A move copies the pointer, a copy is refused
  (E160), and no call gives the bytes back. The block is overwritten and freed when the key is
  dropped, also on a path that fails. OpenSSL wipes its own copies.
- **Not wiped:** the bytes you made the key from, what `derive_bytes` wrote, tags (`hmac.check` leaves the right one
  on the stack, also after `WrongTag`), registers and spilled values, swap and
  core dumps. A trap ends the program without cleanup.
- A `Key` and an unfinished hash hold a C pointer, so they stay in the task that made them (E304).
  A parallel task cannot call this library at all (E305).

## Cost

Instructions for one call in a release build on x86-64, beside `openssl speed` (OpenSSL 3.0.13, a
processor with SHA instructions):

| Data | `sha256.digest` | `openssl speed` | `sha512.digest` | `openssl speed` | `hmac.make` | `openssl speed` |
| --- | --- | --- | --- | --- | --- | --- |
| 64 B | 4,592 | 1,855 | 7,155 | 4,413 | 14,362 | 2,901 |
| 1 KiB | 7,142 | 4,412 | 26,427 | 23,705 | 16,901 | 5,459 |
| 1 MiB | 2,789,703 | 2,795,881 | 19,696,676 | 19,714,611 | 2,799,462 | 2,796,852 |

The difference is a fixed part of each call: OpenSSL looks its algorithm up again, and `hmac.make` sets up the
key again, while `openssl speed` keeps both. `hkdf.derive` of 32 bytes takes about 63,000.

## What is constant in time

- `hmac.check` and `secret.check` compare with OpenSSL's `CRYPTO_memcmp`: the time depends on the
  length and not on where the first different byte is. A different length ends at once, so **the length of
  a secret is not secret**. The time of hashes, tags and derivations depends on the lengths too.
- **Crank itself promises nothing.** The compiler may turn arithmetic on your own bytes into a
  branch, and `==` on slices stops at the first difference. Do not compare secrets or tags with `==`; it
  compiles.
- OpenSSL does not count attackers on the same machine or physical measurements, and so neither does this library.

## What OpenSSL does by itself

This happens below the permissions of Crank; a program that allows the C of this library allows all of it.

- It allocates in the C heap, which `--memory-limit` and `live_allocations` do not count.
- It registers a cleanup that runs when the program exits.
- It reads some environment variables, such as `OPENSSL_ia32cap`, which selects its code for the
  processor. On Ubuntu it also looks for `/proc/sys/crypto/fips_enabled` and `OPENSSL_FORCE_FIPS_MODE`. With
  that mode on and no FIPS module every call gives `LibraryFailed`, and a module is loaded from the folder in
  `OPENSSL_MODULES`. Who sets the environment of a program can run code in it, as with `LD_LIBRARY_PATH`.
- It does **not** read its configuration file or `OPENSSL_CONF`: the library switches that off. So a rule that
  the system sets there is not followed. If other C code in the program starts OpenSSL
  first, that code decides.
- The loader takes the `libcrypto.so.3` that it finds when the program starts, also through `LD_LIBRARY_PATH`. The
  digest in the build report names the file at build time. Security fixes arrive with the
  system's updates, after a restart of the program.

Tests: `tests/test_crypto.py`. Design: [HTTPS and cryptography over a C library](../design/tls-design.md).
