# Pinned service names for guest dial tests

A supervisor can test a local table of names with the private
[`NameGrants` adapter](_names.py). It has no command-line option or
guest import. Ordinary launches still require numeric addresses.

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

Keys contain an ASCII name, the address family (4 or 6) and a nonzero
port. Labels have 1–63 letters, digits or hyphens, with no leading or
trailing hyphen. The last label cannot be all digits. Names have at most
253 characters. ASCII case folds to lowercase. Duplicate keys fail at
construction. Missing keys fail without suffix search, wildcard matching,
family fallback or OS name lookup.

Before launching, `dial_grant` requires the entire answer to match the
independent numeric peer. The [guest dial protocol](guest-endpoints.md)
still requires an exact numeric request and verifies the connected peer.
An attempt consumes the grant even on failure. The table never enters
the guest. See [the loopback tests](../../tests/test_stream_names.py)
for IPv4 and IPv6 exchanges on the interpreter and native backends.
