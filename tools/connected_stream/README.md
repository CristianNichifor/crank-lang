# Run Crank over a connected TCP stream

This standalone POSIX host takes an inherited TCP descriptor and an explicit
numeric peer grant. It checks the peer on the held socket before reading
from it or running a program. It opens no listener, connects to no new peer
and performs no DNS lookup. The guest sees two byte pipes through the
existing `core:io` API. It never inherits the TCP descriptor.

Run from the repository root. Replace the source path with your Crank
entry file. The launching process must pass an open descriptor numbered
3 or higher. Passing an integer without inheriting the socket fails.

```sh
python3 tools/connected_stream/run.py tools/connected_stream/reply.crk \
  --fd 3 --peer 127.0.0.1:8080 --backend native --timeout 30
```

Here is a complete loopback example. The launcher supplies the grant
from the listener it created. For an existing service, take the expected
peer from trusted configuration independently of the socket being checked.

```python
import socket
import subprocess
import sys

with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    with socket.socket() as stream:
        stream.connect(("127.0.0.1", port))
        with listener.accept()[0] as peer:
            fd = stream.fileno()
            args = [sys.executable, "tools/connected_stream/run.py",
                    "tools/connected_stream/reply.crk", "--fd", str(fd),
                    "--peer", f"127.0.0.1:{port}", "--backend", "interpreter"]
            with subprocess.Popen(args, pass_fds=(fd,)) as child:
                stream.close()
                with peer.makefile("rb") as responses:
                    assert responses.readline() == b"ready\n"
                    peer.sendall(b"hello\n")
                    assert responses.readline() == b"hello\n"
                    peer.shutdown(socket.SHUT_WR)
                    assert responses.readline() == b"done\n"
                assert child.wait() == 0
```

## Operating limits

- Select `interpreter` (default), `native`, `wasm` (Clang Wasm) or
  `direct-wasm`. Native and Clang Wasm require Clang. Both Wasm paths
  require Node. The interpreter allows 50 million steps.
- Supply an exact peer such as `127.0.0.1:8080` or `[::1]:8080`. Use a
  nonzero decimal port without leading zeroes. Unspecified addresses,
  IPv4-mapped IPv6 addresses and zone identifiers are refused.
- Supply trusted Crank source. The tool checks reachable host effects and
  permits only input and output. It also rejects native-only features.
  This check does not sandbox arbitrary code. The tool adds no guest
  socket permissions or production runtime imports.
- Use `io.read` and `io.write_stream` for interactive byte transfers.
  Reads may be short. Native text output can be buffered. Guest stdout,
  including printed text, goes to the peer. Stderr stays local. Use
  explicit status returns for binary protocols because a fallible main
  can write an error message to stdout.
- Give the session exclusive access. The relay can read ahead and keeps
  one pending chunk of at most 64 KiB in each direction, in addition to
  kernel buffers. EOF from the peer closes guest input while output
  continues. The host closes its descriptor on exit. Other copies held
  by the launcher must also close before the peer can observe EOF.
- `--timeout` sets the entire session budget in seconds (default 30,
  maximum 86400), starting at guest launch. It includes interpreter
  loading and excludes ahead-of-time builds. A timeout kills the guest.
  A completed run returns the guest exit status.

Run the integration tests with
`python3 -m unittest discover -s tests -p test_connected_stream.py`.
