"""Producer-owned emitted C fragment reuse, without timing measurements."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class EmittedCReuseTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\n'
                              'root = Path(__file__).parent\n' + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S',
                                     str(ROOT / 'semantic_session.py'), str(script)],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_scalability_generic_callers_reuse_c_and_preserve_helper_set(self):
        self.client('''
            from emitted_c import CEmissionSession
            from benchmark_scalability import generate_workload, mutate
            from modules import ModuleLoader
            from ir import lower
            from backend import CBackend
            from frontend import Node
            from pathlib import Path

            def emitted(result):
                return (result.source, result.manifest, result.native_header,
                        tuple(result.native_modules.items()), result.native_entry)

            def fresh(entry):
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
                assert not diagnostics
                ir = lower(checker, stable_bindings=True)
                backend = CBackend(ir)
                source, manifest = backend.generate()
                return (source, manifest, backend.native_header,
                        tuple(backend.native_modules.items()), backend.native_entry)

            workload = generate_workload(root, lines=120, modules=2)
            session = CEmissionSession()
            cold = session.compile(workload.source)
            assert cold.body_hits == 0
            assert cold.eligible_bodies_emitted >= 2
            assert emitted(cold) == fresh(workload.source)

            unchanged = session.compile(workload.source)
            assert unchanged.body_hits >= 2
            assert unchanged.eligible_bodies_emitted == 0
            assert emitted(unchanged) == fresh(workload.source)

            mutate(root, 'leaf-body')
            edited = session.compile(workload.source)
            assert edited.body_hits >= 1
            assert edited.eligible_bodies_emitted >= 1
            assert emitted(edited) == fresh(workload.source)

            # Mutating a returned compatibility IR cannot poison stored source
            # snapshots or cached C text.
            for fn in edited.ir.functions.values():
                if fn.value.startswith('m') and fn.attrs.get('source_declaration_id'):
                    fn.attrs['post_emission_poison'] = True
                    break
            recovered = session.compile(workload.source)
            assert recovered.body_hits >= 2
            assert emitted(recovered) == fresh(workload.source)
            session.close()
        ''')

    def test_returned_ir_and_outputs_cannot_poison_session(self):
        self.client('''
            from emitted_c import CEmissionSession
            from modules import ModuleLoader
            from ir import lower
            from backend import CBackend
            from frontend import Node

            path = root / 'main.uni'
            path.write_text('fn leaf(x:i32)->i32 { return x+1 }\\n'
                            'fn other(x:i32)->i32 { return x+2 }\\n'
                            'fn main()->i32 { return leaf(1)+other(2) }')
            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                assert not diagnostics
                backend = CBackend(lower(checker, stable_bindings=True))
                source, manifest = backend.generate()
                return (source, manifest, backend.native_header,
                        tuple(backend.native_modules.items()), backend.native_entry)
            session = CEmissionSession()
            first = session.compile(path)
            expected = (first.source, dict(first.manifest), first.native_header,
                        tuple(first.native_modules.items()), first.native_entry)
            assert expected == fresh()
            leaf = first.ir.functions['leaf']
            pending = [leaf]
            while pending:
                node = pending.pop()
                if type(node) is not Node: continue
                if node.kind == 'literal':
                    node.value = 999
                    break
                pending.extend(child for child in node.children if type(child) is Node)
                for value in node.attrs.values():
                    if type(value) is Node: pending.append(value)
                    elif type(value) in (list, tuple): pending.extend(
                        child for child in value if type(child) is Node)
                    elif type(value) is dict: pending.extend(
                        child for child in value.values() if type(child) is Node)
            else: raise AssertionError('no mutable body literal found')
            first.manifest.clear()
            first.native_modules.clear()
            second = session.compile(path)
            actual = (second.source, second.manifest, second.native_header,
                      tuple(second.native_modules.items()), second.native_entry)
            assert second.body_hits >= 2
            fresh_bundle = fresh()
            assert fresh_bundle == expected
            assert actual == fresh_bundle
            session.clear()
            cold_again = session.compile(path)
            assert cold_again.body_hits == 0
            session.close()
            try: session.compile(path)
            except RuntimeError: pass
            else: raise AssertionError('closed emission session accepted work')
        ''')

    def test_cached_body_keeps_its_complete_helper_requirements(self):
        self.client('''
            from emitted_c import CEmissionSession
            from modules import ModuleLoader
            from ir import lower
            from backend import CBackend
            path = root / 'main.uni'
            source = ('fn early(x:i32)->i32 { return x+1 }\\n'
                      'fn late(x:i32)->i32 { return x+2 }\\n'
                      'fn main()->i32 { return early(1)+late(2) }')
            path.write_text(source)
            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                assert not diagnostics
                backend = CBackend(lower(checker, stable_bindings=True))
                c, manifest = backend.generate()
                return (c, manifest, backend.native_header,
                        tuple(backend.native_modules.items()), backend.native_entry)
            session = CEmissionSession()
            first = session.compile(path)
            assert first.eligible_bodies_emitted >= 2
            path.write_text(source.replace('return x+1 }', 'return 0   }'))
            second = session.compile(path)
            assert second.body_hits == 1
            assert second.eligible_bodies_emitted >= 1
            bundle = (second.source, second.manifest, second.native_header,
                      tuple(second.native_modules.items()), second.native_entry)
            assert bundle == fresh()
            assert 'uni_checked_i32_add' in second.source
            session.close()
        ''')

    def test_emission_failure_does_not_publish_staged_fragments(self):
        self.client('''
            from emitted_c import CEmissionSession
            from backend import CBackend
            from unittest.mock import patch
            path = root / 'main.uni'
            original = ('fn left(x:i32)->i32 { return x+1 }\\n'
                        'fn right(x:i32)->i32 { return x+2 }\\n'
                        'fn main()->i32 { return left(1)+right(2) }')
            path.write_text(original)
            session = CEmissionSession()
            first = session.compile(path)
            previous = dict(session._bodies)
            path.write_text(original.replace('return x+1', 'return x+9'))
            with patch.object(CBackend, 'helper_source', side_effect=RuntimeError('injected')):
                try: session.compile(path)
                except RuntimeError as error: assert str(error) == 'injected'
                else: raise AssertionError('injected emission failure was ignored')
            assert session._bodies == previous
            recovered = session.compile(path)
            _, checker, diagnostics, _ = __import__('modules').ModuleLoader(
                stable_identities=True).load(path)
            assert not diagnostics
            backend = CBackend(__import__('ir').lower(checker, stable_bindings=True))
            source, manifest = backend.generate()
            assert (recovered.source, recovered.manifest, recovered.native_header,
                    tuple(recovered.native_modules.items()), recovered.native_entry) == (
                    source, manifest, backend.native_header,
                    tuple(backend.native_modules.items()), backend.native_entry)
            assert recovered.body_hits >= 1
            session.close()
        ''')

    def test_symbol_environment_and_signature_changes_force_safe_misses(self):
        self.client('''
            from emitted_c import CEmissionSession
            from modules import ModuleLoader
            from ir import lower
            from backend import CBackend
            path = root / 'main.uni'
            source = ('fn leaf(x:i32)->i32 { return x+1 }\\n'
                      'fn mode(x:i32)->i32 { return x+2 }\\n'
                      'fn main()->i32 { return leaf(1)+mode(2) }')
            path.write_text(source)
            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                assert not diagnostics
                backend = CBackend(lower(checker, stable_bindings=True))
                c, manifest = backend.generate()
                return (c, manifest, backend.native_header,
                        tuple(backend.native_modules.items()), backend.native_entry)
            def bundle(result):
                return (result.source, result.manifest, result.native_header,
                        tuple(result.native_modules.items()), result.native_entry)
            session = CEmissionSession()
            assert session.compile(path).body_hits == 0
            path.write_text(source.replace('fn mode(', 'export fn mode('))
            exported = session.compile(path)
            assert exported.body_hits == 0
            assert bundle(exported) == fresh()
            exported_source = path.read_text().replace(
                'leaf(x:i32)', 'leaf(y:i32)').replace('return x+1', 'return y+1')
            path.write_text(exported_source)
            signature_changed = session.compile(path)
            assert bundle(signature_changed) == fresh()
            assert signature_changed.body_hits == 1
            # Appending a declaration leaves existing source locations intact,
            # but changes the complete function-symbol environment.
            path.write_text(exported_source + '\\nfn extra(x:i32)->i32 { return x }\\n')
            renumbered = session.compile(path)
            assert renumbered.body_hits == 0
            assert bundle(renumbered) == fresh()
            session.close()
        ''')


if __name__ == '__main__':
    unittest.main()
