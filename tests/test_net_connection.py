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


def crank(*args, source=GUEST):
    return subprocess.run([sys.executable, ROOT / 'crank', *args, source], input=b'ordinary stdin',
                          capture_output=True, timeout=30)


class ConnectionTests(unittest.TestCase):
    def test_stdio_is_not_a_grant(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = crank('run', '--backend', backend)
                self.assertEqual(result.returncode, 77, result.stderr)
                self.assertEqual(result.stdout, b'')

    def test_hosted_wasm_checks(self):
        result = crank('check', '--target', 'wasm')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_hosted_wasm_still_requires_network_permission(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / 'main.crk'
            source.write_bytes(GUEST.read_bytes())
            (folder / 'crank.toml').write_text('[permissions]\nproject = ["output","anywhere"]\n')
            for backend in ('clang', 'direct'):
                with self.subTest(backend=backend):
                    result = crank('build', '--target', 'wasm', '--wasm-backend', backend,
                                   '-o', folder / 'out', source=source)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b'error[E410]: project uses network', result.stderr)
                    self.assertFalse((folder / 'out/module.wasm').exists())

    def test_target_refusal(self):
        result = crank('build', '--target', 'native', '--profile', 'freestanding')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'P001', result.stderr)
        self.assertIn(b'host_net_take', result.stderr)
        for backend in ('clang', 'direct'):
            for options, host in ((('--wasi',), b'WASI'), (('--component',), b'Wasm components'),
                                  (('--profile', 'freestanding'), b'freestanding Wasm')):
                with self.subTest(backend=backend, options=options):
                    result = crank('build', '--target', 'wasm', '--wasm-backend', backend, *options)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b'stream-net.crk:2:1: error[E209]: core:net is not available on ' + host,
                                  result.stderr)

    def test_wasi_refuses_already_lowered_program_at_import(self):
        from crank_lang.backends.c.backend import build as clang
        from crank_lang.backends.direct_wasm.direct_wasm import build as direct

        program = checked(GUEST)
        with tempfile.TemporaryDirectory() as temp:
            for build, options in ((clang, {'target': 'wasm'}), (direct, {})):
                with self.subTest(backend=build.__module__):
                    output = Path(temp) / 'out'
                    with self.assertRaises(Fault) as caught:
                        build(program, output, wasi=True, **options)
                    diagnostic = caught.exception.diagnostic
                    self.assertEqual(diagnostic.code, 'E209')
                    self.assertEqual(diagnostic.token.line, 2)
                    self.assertFalse(output.exists())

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
