# HTTPS and cryptography over a C library

Status: partly built.

- Built: slice 0 ([C inputs of a library](../../SPEC.md#c-inputs-of-a-library)) and slice 1, as the library
  [`libraries/crypto`](../reference/crypto.md). It is a library of its own and not a part of `tls`: a program is asked to
  accept, and links, only `libcrypto` for a hash. Slice 2 as [`libraries/tls`](../reference/tls.md), without a C file of
  its own, and its example [`https_get`](../../applications/https_get/README.md), which `crank-stream --direct` runs. That
  page has the real names of the calls and errors where they differ from section 3.
- Not built: everything else in sections 2 to 7. No other module, option or package named here exists unless the text
  says "today".
- Approved by the owner on 2026-12-25: slices 0, 1 and 2, for Linux only, on the system's OpenSSL. Slices 3 to 6, and
  with them the pinned archives for macOS and Windows, need a new approval. The client stays experimental until
  somebody outside the project has reviewed it.

**Recommendation.** Wrap **OpenSSL**, written against the functions of 3.0 and tested on 3.5 LTS. Ship it as a separate
pinned library named `tls`, not as part of `core:`. Link the system's copy on Linux and a pinned static archive on
macOS and Windows. The library gets bytes, never a socket: Crank moves the encrypted bytes over `core:net`. Start with
a client whose checks cannot be switched off. It is native only; the interpreter and both Wasm forms keep the TLS that
`crank-stream` does for them [today](../../tools/connected_stream/tls.md).

"Probe" is a program run on commit c25abaa82 on 2026-12-25 (section 9). Web pages were read on the same day.

## 1. Which library

Writing TLS in Crank is out of the question: [the general plan](general-purpose.md) asks for an established provider,
and the compiler promises nothing about timing (section 4.4).

| | Licence | Supported until | Interface for C |
| --- | --- | --- | --- |
| **OpenSSL** | [Apache-2.0](https://openssl-library.org/source/license/index.html) from 3.0 | [3.5 LTS: 2030-04-08; 4.0: 2027-05-14; 4.1: 2027-11-23](https://openssl-library.org/policies/releasestrat/index.html) | [API and ABI kept within a major version](https://openssl-library.org/policies/general/versioning-policy/) |
| BoringSSL | [Apache-2.0](https://raw.githubusercontent.com/google/boringssl/main/LICENSE) | no releases to support | ["no guarantees of API or ABI stability"; third parties are advised not to depend on it](https://boringssl.googlesource.com/boringssl/+/HEAD/README.md) |
| AWS-LC | [Apache-2.0 or ISC, with parts under MIT and BSD-3-Clause](https://raw.githubusercontent.com/aws/aws-lc/main/LICENSE) | dates not found | most of OpenSSL's; [about nine releases in two months](https://github.com/aws/aws-lc/releases) |
| LibreSSL | [ISC and the old OpenSSL licence, with its advertising clause](https://raw.githubusercontent.com/libressl/portable/master/COPYING) | [a branch every six months, each kept one year after its OpenBSD release](https://www.libressl.org/releases.html) | ["not ABI compatible" with OpenSSL or always with itself; OpenSSL 1.1 API](https://raw.githubusercontent.com/libressl/portable/master/README.md) |
| mbedTLS | [Apache-2.0 or GPL-2.0-or-later](https://github.com/Mbed-TLS/mbedtls) | [3.6 LTS: March 2027; 4.1 LTS: March 2029](https://github.com/Mbed-TLS/mbedtls/blob/development/BRANCHES.md) | API stable within a major; ABI kept in an LTS as far as possible |
| rustls-ffi | [Apache-2.0, ISC or MIT](https://github.com/rustls/rustls-ffi) | dates not found | "no guarantees about ABI stability"; needs Rust to build |
| Schannel | part of Windows | with Windows | [TLS 1.3 only from Windows 11 and Server 2022](https://learn.microsoft.com/en-us/windows/win32/secauthn/protocols-in-tls-ssl--schannel-ssp-) |
| Network.framework | part of macOS | with macOS | [C functions](https://developer.apple.com/documentation/network) that own the connection; the older [Secure Transport](https://developer.apple.com/documentation/security/secure-transport) is "legacy" and ends at TLS 1.2 |

**Platforms.** OpenSSL has build targets for Linux, macOS and Windows, and
[Windows on ARM64](https://github.com/openssl/openssl/blob/openssl-3.5/NOTES-WINDOWS.md) has its own. AWS-LC's
[list of tested systems](https://github.com/aws/aws-lc/blob/main/README.md) has Linux, macOS and Windows x86-64, not
Windows ARM64. LibreSSL's change log names Windows ARM64 as tested since 3.8.1.

**Security record.** Counts of advisories do not compare well: a project that looks harder finds more.

- OpenSSL: the part of its [2026 list](https://openssl-library.org/news/vulnerabilities/index.html) that I read has
  about 70 entries, two of them High (CVE-2026-45447 in PKCS#7, CVE-2026-84782 in DTLS), beside CVE-2025-15467 in CMS,
  High, published in January 2026. Many concern QUIC, DTLS, CMS and ECH, which this wrapper never calls. The page was
  not read to its end. The project [warns before a release that fixes a
  vulnerability](https://openssl-library.org/policies/general/security-policy/).
- mbedTLS: its [releases of 2026](https://github.com/Mbed-TLS/mbedtls/releases) list 11 advisories in March, 13 to 19
  in July and 21 to 22 in November, depending on the branch.
- rustls: [six advisories](https://github.com/rustls/rustls/security/advisories), one High. It has the memory safety of
  Rust, but its cryptography is AWS-LC, in C and assembly.

**Size.** On Ubuntu 24.04 x86-64, version 3.0.13 has 0.7 MB (`libssl.so.3`) and 5.3 MB (`libcrypto.so.3`), measured. A
static link was not measured. mbedTLS calls itself small and gives no number.

**How it arrives.** Linux distributions ship and patch it: Debian 13 has
[3.5.10](https://security-tracker.debian.org/tracker/source-package/openssl), Ubuntu 26.04
[3.5.5 and 24.04 has 3.0.13, both patched](https://ubuntu.com/security/notices/USN-8847-1). Homebrew has
[3.5.10](https://formulae.brew.sh/api/formula/openssl@3.json). Windows has none; the project published a
[testing installer](https://groups.google.com/a/openssl.org/g/openssl-announce/c/fKDlULkoh4U) in August 2026 and plans a
stable one with 4.1.

**Why OpenSSL.** It is the only one with all of: a licence that fits MIT/Apache, a kept C ABI, a branch supported past
2029, all our systems, and an update that reaches a program without our work. Its price is size and a large, old
interface that is easy to use wrongly. The wrapper exists to take that price away.

**When to choose another.** mbedTLS, if a program must be small, or be built from source for a system without OpenSSL.
AWS-LC, if [formally verified parts](https://github.com/aws/aws-lc/blob/main/README.md) or its FIPS branches are a
requirement; most of the wrapper would carry over. The systems' own, if a company's certificate rules on Windows or macOS must hold in full; that is two more wrappers.

**Versions.** OpenSSL 4.0 [removed SSLv3 and engines and changed signatures of
functions](https://github.com/openssl/openssl/blob/master/NEWS.md), and its library is `.so.4`. 5.0 is planned for
October 2027, then a major version every two years. So the wrapper names the majors it was tested with and refuses any
other when it is built. The next LTS is planned for April 2027; moving to it is one planned change, with three years
left on 3.5.

## 2. How it gets into a program

### 2.1 Where the wrapper lives

`core:` may not depend on C ([interop](interop-design.md), section 3). `vendor:` is the planned place, but it does not
exist: an import is E291 today. So the wrapper starts as an ordinary named library beside the compiler's repository.

```toml
# with [collections] tls = "deps/tls" and allow-unsafe = ["tls"] in [package]
[permissions]
project = ["network", "clock", "files"]
tls = ["network", "clock", "random", "extern", "unsafe"]
```

- `crank.lock` pins every `.crk` file of `tls`. Without `allow-unsafe` the import is E805, with a changed file E802.
- `project` should need neither `extern` nor `unsafe`. **Today it does need `extern`:** `--link-library` and
  `--foreign-object` count for `project` (SPEC.md, "Native scalar C imports"), so every program with TLS would have to
  open itself to all of C. And the lock pins no C file, and `crank.toml` cannot name one. Slice 0 closes these gaps.
- One rule makes `vendor:` necessary later: only a library that ships with the compiler may state that a record with a
  C pointer is safe to give to a task. Without that a TLS stream stays in the task that opened it (E304).

### 2.2 System copy or pinned copy

| | Linux: the system's | macOS and Windows: pinned |
| --- | --- | --- |
| Build | `--link-library ssl --link-library crypto` | static archive per target, `--foreign-object` |
| Recorded in `module.native.json` | name, path, SHA-256 of the file at build time | SHA-256 of the archive |
| A security fix arrives | with the system's update, after a restart of the program | only by a new archive and a **new build and release** |
| A wrong copy | the loader wants `libssl.so.3`; the wrapper also checks the version when it starts | cannot happen |

- Linux needs the development package (`libssl-dev`): the link looks for `libssl.so` without a number. Probe on a
  machine without it: "the linker finds no libcrypto.so or libcrypto.a". It also brings the headers, with which
  `--foreign-header` compares our declarations (E213).
- The recorded digest names what the build saw, not what runs a month later. That is the point of the system's copy,
  and the build report must say so in words.
- The pinned archives are built by a separate, written-down job from the project's source archive, whose digest is in
  the repository. **`crank build` fetches nothing**, and a missing archive is an error that names the target.
- A pinned copy needs a duty: somebody follows the OpenSSL announcements and publishes a new archive (question 4).
  `crank sbom` must list the version, which nothing records today.
- **Cross builds** do not work with C inputs today: an object must match the host. A Windows program with TLS is built
  on Windows. That limit stays.

### 2.3 What the library does by itself

These happen below the permissions of Crank, and the page of the library must say so: it takes its own random bytes
from the system, uses the C heap (outside `--memory-limit`), and registers a cleanup at exit. By default it also reads
[a configuration file](https://github.com/openssl/openssl/blob/openssl-3.5/doc/man3/OPENSSL_init_crypto.pod). The
wrapper switches that off (`OPENSSL_INIT_NO_LOAD_CONFIG`), so that no file outside the program's grants changes its
security. The price: a system-wide policy in that file, as some distributions have, is not followed.

## 3. The Crank interface

### 3.1 A client

Proposal. A stub with these signatures and this caller passes `crank check` today.

```text
let roots = ..                                       // PEM bytes the program read with its own file grant
let tls = try client.client(roots, client.Protocols.Http1)

fn ask(tls: ref client.Client, socket: net.GrantedConnection, clock: time.Clock, answer: mut []u8) -> client.Error!usize {
    let stop = net.cancel_signal()
    let limit = time.now(clock) + time.from_seconds(10)
    mut stream = try client.connect(tls, "example.test", move socket, ref stop, clock, limit)
    defer client.discard(move stream)
    try client.write_all(mut stream, "ping", ref stop, clock, limit)
    mut have: usize = 0
    while have < answer.len {
        let count = try client.read(mut stream, mut answer[have..], ref stop, clock, limit)
        if count == 0 { break }                      // the peer said goodbye; a cut is an error
        have += count
    }
    try client.finish(mut stream, ref stop, clock, limit)
    return have
}
```

- **Checks are always on.** `connect` takes the name as an argument that cannot be left out, and an empty name is an
  error. OpenSSL needs three separate calls for this and [checks no name if the name is
  empty](https://github.com/openssl/openssl/blob/openssl-3.5/doc/man3/SSL_set1_host.pod); the wrapper makes all three
  or fails. There is no `insecure` option and no callback that can accept a bad certificate. A test gives its own test
  authority as `roots`, which is the honest way. An address instead of a name is refused in the first version.
- **Trust** is a value that the program passes: `roots`, PEM bytes. The wrapper never calls the library's "default
  locations", because [`SSL_CERT_FILE` and `SSL_CERT_DIR`](https://github.com/openssl/openssl/blob/openssl-3.5/doc/man3/SSL_CTX_load_verify_locations.pod)
  in the environment would then decide whom the program trusts. On Linux the program reads the distribution's bundle
  with a file grant. macOS and Windows keep their roots behind own interfaces; until slice 5 a program there brings a
  bundle and must renew it. Revocation is not checked in the first version, and the documentation says so.
- **Versions** 1.2 and 1.3, set by the wrapper, with no way to lower them. In 1.2 only AEAD ciphers with a fresh key
  exchange. No renegotiation, no compression, no early data (it can be replayed).
- **ALPN**: `Protocols` is a closed enum, first `Any` and `Http1`. If the program asked for a protocol and the server
  chose none, `connect` fails with `NoCommonProtocol`.
- **Time limits**: every call that waits takes the stop signal, clock and deadline that `core:net` takes. `connect`
  spends one limit on the whole handshake. A slow peer cannot extend it by sending one byte at a time.

### 3.2 Errors

`Error` includes `net.TransferError` (`DeadlineExceeded`, `Cancelled`, `ConnectionReadFailed` and so on) and adds
`Untrusted { reason: u32 }`, `WrongName`, `Refused { alert: u8 }`, `NoCommonProtocol`, `Protocol`, `Truncated`,
`BadTrust` and `LibraryTooOld`.

`reason` is the library's number, which fits the 8 bytes of [errors with data](error-data-design.md); a function gives
its text. Probe: 62 for another host, 18 for an unknown issuer, 10 for an expired certificate. OpenSSL keeps an error
list per thread, which [must be empty before each call](https://github.com/openssl/openssl/blob/openssl-3.5/doc/man3/SSL_get_error.pod).
The wrapper clears it, calls, and reads the result with no waiting in between, so tasks cannot mix their errors.

### 3.3 Bytes, grants and ownership

- OpenSSL reads and writes memory buffers (memory BIOs). When it wants more, Crank waits on `core:net` with the
  deadline, then calls again. C never waits, never sees a descriptor and cannot connect anywhere.
- A program needs the grants it needs for plain TCP: the peer from the launcher, `network`, `clock`, and `files` for the
  roots. **TLS adds no authority.** The name in `connect` chooses which certificate is accepted, not where to connect.
- **`crank-stream` refuses such a program** ("stream program has forbidden effects: extern, unsafe") unless
  `--allow-c NAME` names the library, which slice 0 adds. C is then not limited by the other grants.
- Each C object is a private pointer in a type with `Cleanup` ([C handles](c-handles-design.md), option A). The
  compiler then refuses a copy (E160) and a forgotten end of the stream (E331); both were checked on stubs without C.
- The trap "the parent closes first" does not exist here: a session [counts as a user of its
  configuration](https://github.com/openssl/openssl/blob/openssl-3.5/doc/man3/SSL_new.pod). Probe: the configuration was
  dropped before the handshake and all cases passed. No view or reference field is needed.
- A few operations are C macros, and some take a C `long`, which has 32 bits on Windows and has no name in `base:c`.
  The wrapper therefore has a small C file for them, which must be compiled per target like the archive.

### 3.4 Close, and cut connections

[RFC 8446, section 6.1](https://www.rfc-editor.org/rfc/rfc8446#section-6.1): without the closing alert the receiver
"cannot know that all the data that was sent has been received".

- `read` returns 0 only after the closing alert. If the TCP connection ends without it, the result is `Truncated`. This
  is never softened, although some servers close that way. A caller that knows its length (HTTP with a
  `Content-Length`) has all its bytes before it would see the error.
- `finish` sends our closing alert. It does not wait for the peer's. It can fail, so it is separate from `discard`.
- `discard` frees memory and closes the socket. It sends nothing and cannot fail, so it fits `defer`.
- After an error the stream is finished: every later call gives an error. After a cut nothing more is written. Probe:
  a first version sent the library's last alert into the dead socket and was killed by SIGPIPE.

### 3.5 HTTP, and the server

`core:http_exchange` takes a `net.Connection` by its type, so it cannot run over a TLS stream. The first HTTPS client
uses the parts that work on memory: `core:http_write` for the head and `core:http` for the reply. Making the exchange
accept both streams is a change of its own, with a cost to measure.

A server is a later slice: a private key and certificate chain, a limit on open handshakes, and the
[listener](listener-design.md) with one task per client, which needs `vendor:` (section 2.1). Client certificates come
with it or later.

## 4. Cryptography

### 4.1 The set

| Need | Choice | Shape |
| --- | --- | --- |
| Hash | SHA-256, SHA-512 | whole slice, and piece by piece |
| Authenticate with a key | HMAC-SHA-256 | `make`, and `check`, which compares in constant time |
| Keys from a key | HKDF-SHA-256 | `label` is required, so that two uses get two keys |
| Encrypt | AES-256-GCM, ChaCha20-Poly1305 | only through a `Sealer` (4.2) |
| Check a signature | Ed25519, ECDSA P-256, RSA-PSS from 2048 bits | check only |
| Random bytes | `random.fill` of [`core:random`](../reference/random.md) | exists; no second source |
| Compare secrets | [`CRYPTO_memcmp`](https://github.com/openssl/openssl/blob/openssl-3.5/doc/man3/CRYPTO_memcmp.pod) | the length is public |

**Left out on purpose:** MD5, SHA-1, CBC and ECB, encryption without authentication, RSA encryption, any function that
takes a raw nonce, making signatures and keys (key storage comes first), and a choice of algorithm by text. Password
hashing is missing too: it is needed only once a program stores passwords, and needs its own decision.

### 4.2 Nonces

The same nonce twice under one key breaks both ciphers. So no function takes a nonce:

```text
mut box = try seal.sealer(key, ref source, mut salt)          // salt: 32 fresh random bytes, sent with the messages
let size = try seal.seal(mut box, data, context, mut into)    // number 0, 1, 2 ..
```

- `sealer` draws a random salt and derives a fresh key from `key` and the salt with HKDF. The nonce is a counter inside
  the sealer. Two sealers from the same `key`, also after a restart, have different keys; no state is stored.
- Copying a sealer would repeat numbers. It is refused at compile time (E160, checked on a stub).
- After 2^32 messages `seal` gives `TooMany`. The opener gets the salt and expects the numbers in order, so a removed or
  repeated message is found; the program itself must mark the last one. `open` clears its output and gives one error, `Damaged`, whatever was wrong.
- The parts are standard, the composition is ours. **Somebody with experience in cryptography must review it before it
  is used.** AES-GCM-SIV would forgive a repeated nonce, but OpenSSL has it only
  [from 3.2](https://github.com/openssl/openssl/blob/openssl-3.5/doc/man7/EVP_CIPHER-AES.pod), and Ubuntu 24.04 has 3.0.

### 4.3 Clearing keys

A key in a Crank record is copied by each `move`, and a plain write of zeros before the end may be removed by the C
compiler. So a key lives in one C allocation behind a private pointer. A move copies only the pointer, and `Cleanup`
calls [`OPENSSL_cleanse`](https://github.com/openssl/openssl/blob/openssl-3.5/doc/man3/OPENSSL_malloc.pod), which is made
not to be optimised away. Not covered: the caller's own bytes from which the key was made, registers and spilled values,
swap, core dumps, and a trap, which ends the program without cleanup.

### 4.4 Constant time

**Crank promises nothing here.** The language has no notion of a secret value. The C compiler may turn arithmetic into a
branch, bounds checks depend on indices, and an interpreter or a Wasm engine adds its own timing. So:

- No cryptographic code is written in Crank, not even a comparison. `==` on slices is not for secrets; a warning cannot
  find such a use without a type for secrets, which is not proposed.
- What is constant in time is what OpenSSL makes so. Its [threat
  model](https://openssl-library.org/policies/general/security-policy/) excludes attackers on the same machine and
  physical measurements. We promise no more than that.

## 5. The four backends

| Backend | The `tls` library | TLS today through the launcher |
| --- | --- | --- |
| Native | yes: TLS and cryptography | yes, on POSIX |
| Interpreter | no, E212: it has no C | yes, on POSIX |
| Clang Wasm | no, E212; perhaps later the cryptography, if C is linked for Wasm | yes, on POSIX |
| Direct Wasm | no, E212, and no linker | yes, on POSIX |
| WASI, both forms | no. [wasi-tls](https://github.com/WebAssembly/wasi-tls) is a proposal in phase 1 | no |

This breaks "one meaning on four backends" in the open: a program that imports `tls` is native only, and the compiler
says so at the import. With the launcher's TLS (`--tls-ca`, `--tls-server-name`) the program sees plain bytes and runs
everywhere, but the launcher picks one server and its trust.

## 6. Tests

All on loopback or in memory, with certificates made during the test; nothing contacts the internet.

- **Certificates**: right; another host; unknown issuer; expired; not yet valid; no name; a wildcard at the wrong place;
  a missing intermediate; a certificate that may not issue others used as an issuer; a server key too short. Each case
  has its expected error, for 1.2 and 1.3. A near miss passes: the same certificate with the right name.
- **Hostile peers**: a script that cuts the connection after every byte of a recorded handshake, sends one byte at a
  time, sends random bytes, an oversized record, only 1.1, and data after the closing alert. Expected is always an error
  before the deadline, never a hang, a trap or a clean end.
- **Known vectors**: [Wycheproof](https://github.com/C2SP/wycheproof) (Apache-2.0, pinned commit, copied into the test
  data) and NIST's [ACVP sample files](https://github.com/usnistgov/ACVP-Server) for the hashes. They test our wrapper
  (lengths, order of arguments, error paths), not OpenSSL.
- **Memory**: the C file and the program under AddressSanitizer and UBSan, with allocations made to fail one by one.
- **Versions**: the lowest supported (3.0), 3.5 and the newest 4.x on Linux; the pinned archive on the others.

## 7. Slices

| | Content | Useful alone for | Risk | Needed by |
| --- | --- | --- | --- | --- |
| 0 | A library may name its C inputs in its own folder: pinned by the lock, counted for that library and not for `project`, listed in the SBOM with version and licence. `crank-stream` can allow C | every C wrapper | medium: it changes the build and the permissions | all |
| 1 | Hash, HMAC, HKDF, constant-time compare | checksums, signed cookies and webhooks | low: small interface, known vectors | 3 |
| 2 | TLS client on Linux, roots as PEM; an example that fetches one HTTPS page | calling web services | high: errors here are silent security holes; needs an outside review | 4, 5, 6 |
| 3 | `Sealer`, `Opener`, check of signatures | encrypted files, signed releases | high: own composition, needs a review | none |
| 4 | Pinned archives for macOS and Windows with the job that builds them, and the duty to update | TLS on all systems | medium: an old copy stays in shipped programs | 5 |
| 5 | Roots of macOS and Windows | no bundle to renew | medium: the constraints of [the Windows store are not honoured](https://docs.openssl.org/3.5/man7/OSSL_STORE-winstore/) by OpenSSL's own reader | none |
| 6 | Server, in `vendor:`, one task per client | HTTPS services | high: private keys, hostile clients | none |

A reverse proxy in front of the program serves HTTPS until slice 6, so the server blocks nobody.

## 8. Questions for the owner

1. **OpenSSL as the library?** Recommended: yes, 3.0 functions, tested on 3.5 LTS and 4.x.
2. **A separate pinned library first, `vendor:` only with the server?** Recommended: yes. It keeps the compiler free of
   C code and tries the wrapper on real programs first.
3. **Native only, with the launcher's TLS for the other backends?** Recommended: yes, and say so at the import.
4. **System copy on Linux, pinned archive on macOS and Windows, with a duty to publish a new archive for every High or
   Critical fix?** Recommended: yes. Without a person for that duty, build slices 0 to 3 for Linux only.
5. **An outside review before slices 2 and 3 are called ready?** Recommended: yes. Until then they are marked
   experimental. Our tests can show that known mistakes are caught, not that none is left.

## 9. What was run, and what is not confirmed

**Run** (native, Linux x86-64, Ubuntu's OpenSSL 3.0.13, the current compiler with no change):

- A client of 155 lines in Crank over memory buffers and `core:net`, against Python's TLS server on a local socket pair.
  It passed with TLS 1.3 and 1.2, refused another host, an unknown issuer and an expired certificate before any data was
  sent, and reported a cut connection as an error. Without the launcher, which refuses C: a script built the program with
  the socket's descriptors. The development links and the compiler's search path were set by hand.
- SHA-256 of "abc" (first and last byte compared with `sha256sum`) and `CRYPTO_memcmp`, equal and different.
- The interfaces of 3.1 and 4.2 as stubs: the caller passes; a copy is E160; a missing `discard` is E331.

**Not run:** macOS, Windows, ARM64, OpenSSL 3.5 or 4.x, headers (E213), a static archive, ALPN, deadlines, several tasks,
sanitizers, any vector.

**Not confirmed:** the end of the OpenSSL vulnerability list; support dates of AWS-LC and rustls-ffi; sizes of static
builds; whether Homebrew's folder is found by `--link-library` (from the code: probably not); FIPS certificates.
