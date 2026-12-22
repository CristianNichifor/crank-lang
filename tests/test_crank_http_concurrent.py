"""Native loopback service with independent client and supervisor grants."""
from contextlib import contextmanager
from pathlib import Path
import sys
import unittest

from test_connected_stream import pair, receive
from test_net_grants import launch_grants


SOURCE = Path(__file__).resolve().parents[1] / "applications/crank_http/concurrent.crk"
OPTIONS = ("--clock", "--parallel-io", "--threads", "2")
HEALTH = b"GET /health HTTP/1.1\r\nHost: local\r\n\r\n"
STOP = b"POST /stop HTTP/1.1\r\nHost: local\r\nContent-Length: 0\r\n\r\n"
OK = b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n\r\nok"


@unittest.skipUnless(sys.platform in ("linux", "darwin", "win32"), "native socket grants")
class ConcurrentService(unittest.TestCase):
    @contextmanager
    def service(self, expected=0):
        with pair() as first, pair() as second:
            with launch_grants(first, [second], source=SOURCE, options=OPTIONS) as host:
                try:
                    first[0].close()
                    second[0].close()
                    yield first[1], second[1]
                    out, err = host.communicate(timeout=15)
                    self.assertEqual((host.returncode, out, err), (expected, b"", b""))
                    for peer in (first[1], second[1]):
                        self.assertEqual(peer.recv(1), b"")
                finally:
                    if host.poll() is None:
                        host.kill()

    def test_fragment_waits_for_second_response(self):
        with self.service() as (client, supervisor):
            client.sendall(HEALTH[:-1])
            supervisor.sendall(HEALTH)
            self.assertEqual(receive(supervisor, len(OK)), OK)
            client.sendall(HEALTH[-1:])
            self.assertEqual(receive(client, len(OK)), OK)

    def test_shutdown_interrupts_idle_client(self):
        with self.service() as (_, supervisor):
            supervisor.sendall(STOP)
            accepted = b"HTTP/1.1 202 Accepted\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            self.assertEqual(receive(supervisor, len(accepted)), accepted)

    def test_client_cannot_stop_and_unterminated_head_is_bounded(self):
        with self.service() as (client, supervisor):
            client.sendall(STOP)
            denied = b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            self.assertEqual(receive(client, len(denied)), denied)
            supervisor.sendall(b"x" * 4096)
            bad = b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            self.assertEqual(receive(supervisor, len(bad)), bad)

    def test_deadline_on_partial_head(self):
        with self.service(expected=124) as (client, supervisor):
            client.sendall(HEALTH[:-1])
            supervisor.sendall(HEALTH)
            self.assertEqual(receive(supervisor, len(OK)), OK)

    def test_mismatched_supervisor_grant(self):
        with pair() as first, pair() as second:
            wrong = second[0], second[1], first[2]
            with launch_grants(first, [wrong], source=SOURCE, options=OPTIONS) as host:
                _, err = host.communicate(timeout=15)
                self.assertEqual(host.returncode, 1)
                self.assertIn(b"endpoint not granted", err)
