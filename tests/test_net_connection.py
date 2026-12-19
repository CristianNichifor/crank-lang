"""A net.Connection requires a launch grant and must be individually consumed."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.semantics.host_uses import HostUses
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
GUEST = ROOT / 'tests/fixtures/stream-net.crk'


def crank(*args):
    return subprocess.run([sys.executable, ROOT / 'crank', *args, GUEST], input=b'ordinary stdin',
                          capture_output=True, timeout=30)


class ConnectionTests(unittest.TestCase):
    def test_stdio_is_not_a_grant(self):
        for backend in ('interpreter', 'native'):
            with self.subTest(backend=backend):
                result = crank('run', '--backend', backend)
                self.assertEqual(result.returncode, 77, result.stderr)
                self.assertEqual(result.stdout, b'')

    def test_target_refusal(self):
        for args, code in ((('check', '--target', 'wasm'), b'E209'),
                           (('run', '--backend', 'wasm'), b'E209'),
                           (('run', '--backend', 'direct-wasm'), b'E209'),
                           (('build', '--target', 'wasm', '--wasi'), b'E209'),
                           (('build', '--target', 'native', '--profile', 'freestanding'), b'P001')):
            with self.subTest(args=args):
                result = crank(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(code, result.stderr)
                self.assertIn(b'host_net_take' if code == b'P001' else b'core:net', result.stderr)

    def test_private_grant_and_move_only_connection(self):
        start = 'let c = try net.take(move system)\n'
        cases = (
            ('let c = net.Connection { access: system.stdin }', 'E206'),
            ('let leaf = host.take_network(move system)', 'E204'),
            ('let result = host_net_take()', 'E204'),
            ('let result = host_net_close(1)', 'E204'),
            (start + 'let access = c.access\nnet.discard(move c)', 'E206'),
            (start + 'let second = try net.take(move system)', 'E160'),
            (start, 'E331'),
            (start + 'net.discard(move c)\nnet.discard(move c)', 'E160'),
            (start + 'let n = share(c)\nnet.discard(move c)', 'E223'),
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'main.crk'
            for body, code in cases:
                with self.subTest(body=body):
                    path.write_text('import "core:host"\nimport "core:net"\nimport "base:task"\n'
                                    'fn share(comptime T: Type, c: ref T) -> i32 where T: task.Shareable { return 1 }\n'
                                    'fn main(system: host.Host) -> net.Error!void {\n' + body + '\n}\n')
                    with self.assertRaises(Fault) as caught:
                        checked(path)
                    self.assertEqual(caught.exception.diagnostic.code, code, caught.exception.diagnostic.message)

    def test_network_operations_are_charged_independently_of_stdio(self):
        graph = HostUses(checked(GUEST))
        operations = {target: effect for name in graph.reachable(['main'])
                      for effect, (target, _) in graph.direct(name)[0].items()}
        self.assertEqual(operations, {f'host_net_{op}': 'network' for op in ('read', 'write', 'take', 'close')})

    def test_partial_writes_and_cleanup_on_failure(self):
        program = checked(GUEST)
        for failure, status in ((None, 0), ('read', 2), ('write', 2), ('close', 3)):
            with self.subTest(failure=failure):
                reader, writer = Mock(), Mock()
                out = bytearray()

                def send(data):
                    if failure == 'write':
                        raise OSError()
                    out.extend(data[:2])
                    return min(2, len(data))

                writer.write.side_effect = send
                reader.read.side_effect = [OSError()] if failure == 'read' else [b'a', b'bc', b'']
                if failure == 'close':
                    reader.close.side_effect = OSError()
                vm = Interpreter(program, self.fail)
                vm.network_grant = (reader, writer)
                self.assertEqual(vm.run(), status)
                self.assertIsNone(vm.network_connection)
                self.assertIsNone(vm.network_grant)
                reader.close.assert_called_once_with()
                writer.close.assert_called_once_with()
                if failure is None:
                    self.assertEqual(out, b'ready\nabcdone\n')
