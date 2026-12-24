"""Owned generic expansion preserves public isolation and fresh artifacts."""
import unittest
import test_generic_compact_parity as parity


class OwnedGenericExpansionTests(unittest.TestCase):
    client = parity.GenericCompactParityTests.client

    def test_private_stage_avoids_function_root_copies(self):
        self.client('''
            from crank_lang.frontend.generic_data import GenericData
            from crank_lang.frontend import generic_data
            from unittest.mock import patch
            path.write_text('type Box(comptime T:Type){value:T}\\n'
                            'fn first(x:Box(i32))->i32{return x.value}\\n'
                            'fn identity(comptime T:Type,x:T)->T{return x}\\n')
            original_run = GenericData.run
            original_copy = generic_data.clone_ast
            observations = []
            def observe(data, *args, **kwargs):
                if not data.templates:
                    return original_run(data, *args, **kwargs)
                roots = {n.value: n for n in data.program.children if n.kind == 'fn'}
                copied = []
                def copy(value):
                    copied.append(id(value))
                    return original_copy(value)
                with patch.object(generic_data, 'clone_ast', copy):
                    result = original_run(data, *args, **kwargs)
                for name, node in roots.items():
                    actual = next(n for n in result[0].children if n.value == name)
                    # A generic function is handed on as well: each instance is a copy made later.
                    assert actual is node and id(node) not in copied, name
                assert {'first', 'identity'} <= set(roots)
                observations.append(True)
                return result
            with patch.object(GenericData, 'run', observe):
                session.emit(path)
                session.emit(path)
            assert len(observations) == 2, observations
            session.close()
        ''')

    def test_exposed_discovery_and_supplied_graphs_keep_copy_boundaries(self):
        self.client('''
            from crank_lang.frontend.frontend import Parser, RESERVED_DECLARATIONS
            from crank_lang.frontend.generic_data import GenericData
            from crank_lang.frontend.modules import ModuleLoader, ParseCache
            from crank_lang.incremental.semantic_dependencies import _RecordingLoader
            from copy import deepcopy
            source = ('type Box(comptime T:Type){value:T}\\n'
                      'fn first(x:Box(i32))->i32{return x.value}\\n'
                      'fn second(x:Box(i32))->i32{return x.value}\\n')
            path.write_text(source)
            for mode in ('public', 'shared_node', 'shared_token', 'shared_metadata',
                         'root_metadata', 'unknown_metadata', 'loader', 'recording', 'cache'):
                loader = None
                if mode in ('loader', 'recording', 'cache'):
                    loader = (_RecordingLoader() if mode == 'recording' else
                              ModuleLoader(parse_cache=ParseCache() if mode == 'cache' else None))
                    program = loader.discover(path)
                else:
                    program = Parser(source).program()
                first, second = program.children[1:]
                if mode == 'shared_node': second.children = first.children
                if mode == 'shared_token': second.token = first.token
                if mode == 'shared_metadata':
                    first.attrs['extra'] = second.attrs['extra'] = []
                if mode == 'root_metadata': program.attrs['extra'] = first.children
                if mode == 'unknown_metadata': program.attrs['extra'] = object()
                before = deepcopy(first.dump())
                if loader is None:
                    expanded, _ = GenericData(program).run(RESERVED_DECLARATIONS)
                else:
                    checker, diagnostics = loader.check(program)
                    assert not diagnostics, diagnostics
                    expanded = checker.program
                actual = next(n for n in expanded.children if n.value == first.value)
                assert actual is not first, mode
                assert first.dump() == before, mode
        ''')

    def test_public_checker_keeps_generic_input_tree_isolated(self):
        self.client('''
            from crank_lang.frontend.frontend import Parser, Checker
            from copy import deepcopy
            source = ('type Box(comptime T:Type){value:T}\\n'
                      'fn use(x:Box(i32))->i32{return x.value}\\n')
            program = Parser(source).program()
            before = deepcopy(program.dump())
            checker = Checker(program)
            assert checker.check() == []
            assert program.dump() == before
            assert checker.program is not program
            original = next(n for n in program.children if n.value == 'use')
            expanded = checker.functions['use']
            assert expanded is not original
            expanded.children.clear()
            assert program.dump() == before
        ''')

    def test_owned_expansion_revisions_match_exact_fresh_ir_and_full_bundle(self):
        self.client('''
            generic = 'type Box(comptime T:Type){value:T}\\n'
            body = ('export fn caller(x:i32)->i32 { '
                    'let box=Box(i32){value:x} return box.value+1 }\\n')
            path.write_text(generic + body)
            first, _, _ = run()
            warm, _, _ = run()
            assert bundle(first) == bundle(warm)
            path.write_text(generic + body.replace('+1', '+2'))
            changed, _, _ = run()
            assert bundle(changed) != bundle(first)
            run()
            path.write_text(generic + body.replace('value:x', 'value:true'))
            failure()
            path.write_text(generic + body)
            restored, _, _ = run()
            assert bundle(restored) == bundle(first)
            session.close()
        ''')


if __name__ == '__main__':
    unittest.main()
