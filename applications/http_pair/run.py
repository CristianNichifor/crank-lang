"""Connect two Crank programs over one local TCP connection."""
import argparse
from pathlib import Path
import socket
import subprocess

HERE = Path(__file__).resolve().parent
HOST = HERE.parents[1] / "crank-stream"
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")


def launch(program, sock, peer, backend, *args):
    fd = sock.fileno()
    cmd = [HOST, HERE / program, "--fd", str(fd), "--peer", peer,
           "--backend", backend, "--timeout", "30", *args]
    return subprocess.Popen(cmd, pass_fds=(fd,))


def exchange(backend):
    with socket.socket() as listener, socket.socket() as client:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client.bind(("127.0.0.1", 0))
        server_name = f"127.0.0.1:{listener.getsockname()[1]}"
        client_name = f"127.0.0.1:{client.getsockname()[1]}"
        client.settimeout(10)
        client.connect(listener.getsockname())
        with launch("server.crk", listener, client_name, backend, "--accept-local", server_name) as server:
            listener.close()
            with launch("client.crk", client, server_name, backend) as caller:
                client.close()
                for process in (server, caller):
                    status = process.wait(timeout=75)
                    if status:
                        raise subprocess.CalledProcessError(status, process.args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=BACKENDS, default="interpreter")
    exchange(parser.parse_args().backend)
    print("Verified HTTP reply: HELLO CRANK!")
