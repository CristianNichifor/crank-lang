"""One reply per message, including while the caller still owns an open pipe."""
import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "tests/fixtures/stream-frames.crk"
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")


def command(backend):
    return [sys.executable, ROOT / "crank", "run", "--backend", backend, PROGRAM]


def frame(data):
    return len(data).to_bytes(4, "big") + data


class FrameTests(unittest.TestCase):
    def test_short_read_does_not_wait_for_the_whole_buffer(self):
        # The program requests 4096 bytes. Do not send more than one or
        # close the writer until the first response has arrived.
        for backend in BACKENDS:
            with self.subTest(backend=backend), ThreadPoolExecutor(1) as reader:
                cmd = [*command(backend)[:-1], ROOT / "tools/connected_stream/reply.crk"]
                with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as child:
                    try:
                        self.assertEqual(reader.submit(child.stdout.readline).result(timeout=30), b"ready\n")
                        child.stdin.write(b"!")
                        child.stdin.flush()
                        self.assertEqual(reader.submit(child.stdout.read, 1).result(timeout=10), b"!")
                        child.stdin.close()
                        self.assertEqual(child.wait(timeout=15), 0, child.stderr.read())
                        self.assertEqual(child.stdout.read(), b"done\n")
                    finally:
                        if child.poll() is None:
                            child.kill()

    def test_reply_before_eof_and_no_replay(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ThreadPoolExecutor(1) as reader:
                with subprocess.Popen(command(backend), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as child:
                    try:
                        for value in (b"", b"\0a\xff", bytes(range(256)) + b"!"):
                            wire = frame(value)
                            for chunk in (wire[:1], wire[1:4], wire[4:]):
                                child.stdin.write(chunk)
                                child.stdin.flush()
                            reply = reader.submit(child.stdout.read, len(wire)).result(timeout=30)
                            self.assertEqual(reply, wire)
                        child.stdin.close()
                        self.assertEqual(child.wait(timeout=15), 0, child.stderr.read())
                        self.assertEqual(child.stdout.read(), b"")
                    finally:
                        if child.poll() is None:
                            child.kill()

    def test_forward_streams_before_the_frame_is_complete(self):
        for backend in BACKENDS:
            cmd = [*command(backend)[:-1], PROGRAM.with_name("stream-forward.crk")]
            with self.subTest(backend=backend), ThreadPoolExecutor(1) as reader:
                with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as child:
                    try:
                        wire = frame(bytes(range(256)) * 4) + frame(b"end") + frame(b"") * 2
                        # Hold back the rest until even a short chunk is relayed.
                        child.stdin.write(wire[:5])
                        child.stdin.flush()
                        self.assertEqual(reader.submit(child.stdout.read, 5).result(timeout=30), wire[:5])
                        child.stdin.write(wire[5:])
                        child.stdin.close()
                        self.assertEqual(reader.submit(child.stdout.read).result(timeout=30), wire[5:])
                        self.assertEqual(child.wait(timeout=15), 0, child.stderr.read())
                    finally:
                        if child.poll() is None:
                            child.kill()

    def test_forward_validates_header_and_exposes_only_received_payload(self):
        partial = frame(b"abcdefghij")[:-1]
        cases = (
            ((1025).to_bytes(4, "big"), b"Error.FrameTooLarge\n"),
            (b"\0", b"Error.FrameTruncated\n"),
            (partial, partial + b"Error.FrameTruncated\n"),
            (frame(b"") + frame(b"x"), frame(b"") + b"Error.FrameNeedsScratch\n"),
        )
        for backend in BACKENDS:
            cmd = [*command(backend)[:-1], PROGRAM.with_name("stream-forward.crk")]
            for wire, expected in cases:
                with self.subTest(backend=backend, size=len(wire)):
                    run = subprocess.run(cmd, input=wire, capture_output=True, timeout=30)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(run.stdout, expected)

    def test_skip_respects_limit_and_next_message_boundary(self):
        keep = frame(b"yes")
        cases = (
            (frame(bytes(range(256)) * 4) + keep + frame(b"") + keep,
             b"1024\n" + keep + b"0\n" + keep),
            ((1025).to_bytes(4, "big"), b"Error.FrameTooLarge\n"),
            (frame(b"abcdefgh")[:-1], b"Error.FrameTruncated\n"),
        )
        for backend in BACKENDS:
            cmd = [*command(backend)[:-1], PROGRAM.with_name("stream-skip.crk")]
            for wire, expected in cases:
                with self.subTest(backend=backend, size=len(wire)):
                    run = subprocess.run(cmd, input=wire, capture_output=True, timeout=30)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(run.stdout, expected)

    def test_invalid_input_never_echoes_a_partial_message(self):
        for backend in BACKENDS:
            for tail, reason in ((b"\x00", b"FrameTruncated"), (frame(b"ab")[:-1], b"FrameTruncated"),
                                 (b"\xff" * 4, b"FrameTooLarge")):
                with self.subTest(backend=backend, tail=tail):
                    good = frame(b"ok")
                    run = subprocess.run(command(backend), input=good + tail, capture_output=True, timeout=30)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(run.stdout, good + b"Error." + reason + b"\n")

    def test_json_run_retains_the_original_binary_transcript(self):
        data = frame(b"\xff\0") + frame(b"")
        run = subprocess.run([*command("interpreter"), "--json"], input=data,
                             capture_output=True, timeout=30, check=True)
        self.assertEqual(base64.b64decode(json.loads(run.stdout)["stdout_base64"]), data)
