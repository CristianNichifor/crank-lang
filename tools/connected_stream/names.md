# Connect to a pinned service name

A launcher can select a local service by name while its supervisor
retains control of the exact destination. For a service already
listening on loopback, run

```sh
./crank-stream tools/connected_stream/reply.crk \
  --connect-name echo.test:8080 \
  --name-record echo.test=127.0.0.1:8080 \
  --name-record 'echo.test=[::1]:8080' \
  --peer 127.0.0.1:8080
```

Supply `--peer` independently from trusted configuration. The request
selects a name and port. The numeric grant selects the family. Here the
launcher checks the IPv4 answer against `127.0.0.1:8080` and makes one
connection attempt. It never falls back to IPv6. A different address,
absent entry or invalid record anywhere in the table fails before the
launcher builds the guest or opens a socket.

Each `--name-record` pins one numeric endpoint for this launch only.
Use it only with `--connect-name`. The usual [outbound checks](README.md#connect-once)
apply, including the actual connected peer check. By default the guest
receives standard streams on any of the four backends. Add `--network`
for an interpreter or native guest using `net.take`. The guest receives
neither the table nor a DNS capability. This mode does not change
`net.dial` or `net.accept_once`.

## Record matching

Keys contain an ASCII name, the address family (4 or 6) and a nonzero
port. Labels have 1–63 letters, digits or hyphens, with no leading or
trailing hyphen. The last label cannot be all digits. Names have at most
253 characters. ASCII case folds to lowercase. Duplicate keys fail at
construction. Missing keys fail without suffix search, wildcard matching,
family fallback or OS name lookup.

## Guest-request tests

The private [Python adapter](_names.py) also supports checking a
numeric guest request against a pinned entry.

```python
from tools.connected_stream._names import NameGrants

records = NameGrants([('echo.test', '127.0.0.1:8080')])
answer = records.resolve('echo.test', 4, 8080)
peer_from_supervisor = '127.0.0.1:8080'
grant = records.dial_grant('echo.test', 4, 8080, peer=peer_from_supervisor)
```

The supervisor supplies the record table and the permitted peer
independently. Never use an answer to construct the peer permission.
Each lookup returns immutable `core:net_address` bytes. A table can
answer repeated queries. Only the trusted supervisor creates a dial
grant, once per authorized launch.

Before launching, `dial_grant` requires the entire answer to match the
independent numeric peer. The [guest dial protocol](guest-endpoints.md)
still requires an exact numeric request and verifies the connected peer.
An attempt consumes the grant even on failure. The table never enters
the guest. See [the loopback tests](../../tests/test_stream_names.py)
for IPv4 and IPv6 exchanges on the interpreter and native backends.
