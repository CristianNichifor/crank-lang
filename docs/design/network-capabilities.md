# Network capabilities, first slices

Status: partly built.

- Built: [core:net_address](../../core/net_address.crk) (#242, #243; SPEC.md "Numeric network
  addresses") and [core:net](../reference/net.md) (#257, #259): a preconnected stream on the
  interpreter, native and both hosted Wasm backends, and on POSIX and Windows a single dial or
  accept or an ordered batch of up to eight connections.
- Not built: connectors and listeners that a guest can use again. These are section 3 and remain a
  proposal.

These operations follow the host token rules in [SPEC.md](../../SPEC.md) and the [thread and I/O
plan](threads-and-task-io.md). There are no new host capabilities, permissions or socket imports in
the numeric slice.

## 1. Pure address values

The `core:net_address` module holds numeric addresses and endpoints. Parsing
uses strict dotted decimal IPv4, bracketed IPv6 endpoints and decimal ports, with no allocation
or retained input views. The fixed six-octet endpoint encoding carries the
four IPv4 octets and the big-endian port. Use the same typed endpoint at the
authority check and the OS adapter boundary. The adapter constructs the
target's socket address layout explicitly from its fields.

Every address octet and port bit pattern is valid as a value, including
the unspecified address and port zero. Whether an endpoint can be used
for a particular socket operation is decided by that operation's policy.
Parsing or decoding an endpoint grants no authority.

IPv6 uses 16 address octets followed by the same big-endian port. Expanded,
compressed and mixed IPv6 spellings normalize to the same bytes. IPv4-mapped
IPv6 remains in the IPv6 family. The guest request adapter rejects
mapped addresses. Never
strip a scope identifier to compare addresses. Scopes and DNS are unsupported.

The portable module is separate from `core:net`.
Programs that only inspect or encode numeric addresses remain usable on
the interpreter, native, Clang Wasm and Direct Wasm, including WASI preview 1.
Hosted Wasm uses an explicit [`env` network channel](../../HOST-ABI.md#network-channel).
Preview 1 supports one [preconnected stream](../../HOST-ABI.md#wasi-socket) with `--wasi-socket` or one guest dial or accept with `--wasi-requests`. Direct socket resources remain a proposal.

## Guest requests on POSIX and Windows

The [one-shot API](../reference/net.md) consumes the host on every path.
In a [guest request launch](../../tools/connected_stream/guest-endpoints.md),
the launcher waits for a fixed-size request over dedicated pipes. It checks
the operation and exact encoded endpoints against its launch arguments
before opening any socket. A guest that exits without requesting a stream
causes no connection attempt. Preconnected launches still set up TCP on the
host before the guest claims the channel. The two grant modes are distinct.

The launcher verifies the connected peer in both directions. For an inbound
request it also checks the bound local endpoint and closes the listener after
one accept, even if the client fails the peer check. Only after a successful
reply do the pipes carry payload. The [endpoint tests](../../tests/test_net_endpoints.py)
cover these boundaries. The launcher owns the sockets throughout.

## 2. Reusable host authority (proposal)

- A network authority descends from an explicit `Host` leaf. The host can
  supply separate outbound and listening rights. Network access is
  unavailable in the freestanding profile. Preconnected operations use
  the `network` manifest permission and host effect analysis. Numeric address operations remain pure.
- Derive a `net.Connector` from the outbound authority. An attenuation
  operation restricts it to the intersection of its existing allowed
  numeric endpoints and the requested restriction. The constructor and
  access to private capability state stay inside the trusted host layer.
  Public code can construct endpoints, but cannot construct connectors
  or enlarge their rights. Connect checks the normalized numeric endpoint
  against that authority before invoking the host, using the checked
  value itself as the destination.
- Binding and listening draw on separate explicitly restricted listening
  authority. A listener binds one permitted local endpoint. The policy
  must explicitly grant wildcard binds and ephemeral-port requests.
  After an ephemeral bind the assigned local endpoint is checked against
  the policy before the listener is exposed. Acceptance derives a
  connection from the existing listener, with any accepted-peer rules
  enforced before returning that connection.
- `net.Connection` owns its resource and stream position. Consuming
  close/discard, failure cleanup, and non-forgeable tokens follow the
  `MustConsume` pattern used by `FileAccess`. The caller lends a mutable
  connection for reading and writing into caller-owned slices. The
  connector and listener follow the proposed sharing rules in the
  thread and I/O plan, with their resource lifetimes checked. An owned
  connection can be moved to one task. Socket effects remain ordered on
  the caller until their task scheduling contracts are approved.
- Connecting and accepting return typed errors. Failed connection
  establishment and rejected peers release temporary resources before
  returning. The API distinguishes refusal by authority, an unsupported
  target, peer closure and host I/O failure. Reads and writes report
  their actual byte counts. Cancellation and partial-write behavior
  need the decisions in the thread and I/O plan.

No implicit resolver, reconnect, fallback address, background resource
or ambient socket operation is part of the proposal.

## 3. Direct socket resources and evidence (proposal)

1. Pure numeric values, strict parser and endpoint codec. The current
   [network address fixture](../../tests/pass/net-address.crk) checks
   accepted and rejected forms, wire bytes, bounds and allocation
   neutrality across four backends.
2. Review native and WASI 0.2 socket resource lifetimes and permission
   mappings. Decide the concrete token and restriction representations
   with the checker, including the sharing and consumption rules.
3. Implement outbound numeric TCP connection, explicit close and bounded
   byte-slice reads/writes. Add a host adapter for the interpreter and
   native runtime, and the resource import path for both Wasm backends.
   Preview 1 requires the host to connect before the guest claims a stream.
   Keep the pure address module on every target.
4. Implement listening and acceptance with the separate bind authority.
   Test local fixtures using isolated loopback endpoints and dynamically
   assigned ports, including permission refusal before host calls,
   ownership and cleanup on every error path. Exercise actual platform
   runtimes in CI. The fixtures need no external connections.
5. Introduce task-aware blocking calls, then suspension and cancellation
   under the existing concurrency design. Add address families and
   separately authorized DNS resolution after their policy reviews.

The numeric slice does not establish socket availability, concurrency,
TLS, address-family portability or networking speed. Those remain exits
of the corresponding later implementation and measurement slices.

## Connected stream host

The [crank-stream launcher](../../tools/connected_stream/README.md) checks
an explicit numeric peer grant and retains the TCP socket. Its optional
`--request-bytes N` policy shuts down TCP writes after N bytes while keeping
the response path open. By default the guest receives ordinary pipes
through `core:io`. Standard streams never confer the `core:net` grant.

With a preconnected `--network` grant, any of the four backends can claim a dedicated
channel for this launch. The [guest fixture](../../tests/fixtures/stream-net.crk)
claims it with `net.take(move system)`, retries only unsent suffixes on
short writes, and consumes the connection on both success and failure.
A successful write counts bytes accepted by the channel. The launcher
handles TCP transfer, deadlines and final socket cleanup. The guest cannot
change the peer. The [connection tests](../../tests/test_net_connection.py)
exercise missing grants, private construction, task sharing, host failures,
and unsupported targets. See the [language contract](../../SPEC.md)
for exact ownership and transfer rules.

## Private loopback probe

[The host probe](../../tools/checks/loopback_probe.py) exercises the private
numeric policy on TCP and UDP sockets. It accepts only `127.0.0.1` and `::1` and uses
three-second socket timeouts. Its tests grant the full set of possible
loopback port assignments before requesting an ephemeral bind. They keep
the assigned sockets open and grant outbound access to the chosen port.
A separate peer grant controls TCP acceptance and each UDP receive.
The probe discards denied datagrams and rejects payloads over 1,024 bytes.

IPv6 listeners accept IPv6 only. The probe rejects mapped addresses and
nonzero flow or scope fields. UDP destinations must match the socket family.
Both UDP operations check the socket type before transferring bytes because
a connected stream can ignore the destination passed to `sendto`.

After the destination or accepted peer passes its checks, the TCP probe
returns a scoped connection. Each read takes a caller-owned bytearray and
each write takes immutable bytes. Both require 1 to 1,024 bytes. One socket
call reports the actual count, including short transfers. A zero read means
peer EOF. The caller handles any unsent suffix. Timeouts and other socket
errors propagate to the caller. Explicit close consumes the connection.
The enclosing scope closes any remaining connection even on failure.
This models lifetime rules in a trusted Python harness. Checker enforcement
and native and Wasm resource handling remain open.

The probe also lends a cancellable reader or writer with an optional absolute
monotonic deadline. A transfer holds the connection exclusively until it
restores the socket timeout. Overlapping transfers and explicit close fail
while it is busy. Scope exit waits for the bounded operation. Cancellation
takes priority at readiness checkpoints. A completed send or receive always
reports its byte count, even when cancellation races with a partial transfer.
The probe never resends a suffix or runs writes in parallel.

The TCP probe can consume one response from the offline resolver below.
It checks every answer against the caller's outbound grants and the loopback
restriction before opening a socket. It connects to the first numeric answer
once, without a second lookup or fallback to another destination.

Run the bounded fixtures with
`python3 -m unittest discover -s tests -p 'test_loopback_*.py'`.
The Python test harness owns the sockets and policies. This probe
exposes no guest socket API, DNS lookup or production runtime import.

## Private resolution probe

[The offline resolver](../../tools/checks/resolver_probe.py) models a separate
lookup grant for each exact host and service pair. The test harness injects
the answer source. There is no system resolver, search suffix, service
database or socket operation. For this probe, hosts use case-sensitive ASCII
labels without a trailing dot, and services are numeric ports from 1 to 65535.
These choices apply only to the experiment.

The resolver checks the pair before invoking the provider and retains only
the outbound part of the numeric policy. Restriction intersects both the
query set and the outbound destinations. Every returned endpoint must pass
the numeric connect check and have the requested port. A missing, malformed
or denied endpoint, or an interrupted lookup, prevents a partial answer from
escaping. The probe accepts at most 64 answers, counting duplicates, and
rejects the entire response as soon as the provider yields a 65th answer.
Success returns the ordered tuple of checked immutable endpoint
bytes. A consumer uses those bytes directly. Each new lookup checks all
answers again, including IPv4-mapped IPv6 destinations.

Run the offline cases with
`python3 -m unittest discover -s tests -p test_resolver_probe.py`.
