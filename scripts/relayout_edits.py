"""Exact edits for what the rules of relayout.py cannot derive.

NEW_FILES: path -> text. EDITS: (moved path, old text, new text); the old text
is matched after the rules ran and must occur once, or as often as a fourth
item says.
"""
NEW_FILES = {
    'tools/bench/tree_layout.py': r'''"""Read a compiler tree from before or after the sources moved into packages.

A/B tools build old base trees with today's scripts. Until the move every
moved file lay in the repository root under its present name.
"""
from pathlib import Path
import re


def in_tree(tree, path):
    """tree/path, or the file of that name in the root of an old tree."""
    found = Path(tree) / path
    return found if found.exists() else Path(tree) / Path(path).name


def for_tree(source, tree):
    """Helper source whose imports resolve in tree."""
    if (Path(tree) / 'tools' / 'bench').is_dir():
        return source
    source = re.sub(r'\bfrom tools\.(?:bench|profiling) import ', 'import ', source)
    return re.sub(r'\bfrom crank_lang(?:\.\w+)*\.(\w+) import ', r'from \1 import ', source)
''',
}

_SESSION = 'crank_lang/incremental/semantic_session.py'
_CHANGED = 'tools/bench/bench_changed.py'
_ARENA_AB = 'tools/bench/benchmark_config_arena_ab.py'
_NAME = 'crank_lang.incremental.semantic_session'
_GLOBS = "*ROOT.glob('*.py'), *ROOT.glob('*.h'), *ROOT.glob('*.mjs')"
_NEW_GLOBS = ("ROOT/'crank.py', *ROOT.glob('crank_lang/**/*.py'), *ROOT.glob('tools/**/*.py'), "
              "*ROOT.glob('runtime/c/*.h'), *ROOT.glob('runtime/js/*.mjs'), *ROOT.glob('tools/**/*.mjs')")

EDITS = [
    # The strict session pins the package instead of the root modules.
    (_SESSION, '''        self.sources = {p.stem: (p, p.read_bytes()) for p in sorted(_ROOT.glob('*.py'))}
''', '''        self.sources = {_module_name(p): (p, p.read_bytes()) for p in sorted((_ROOT / 'crank_lang').rglob('*.py'))}
'''),
    (_SESSION, '''class _PinnedLoader(importlib.abc.Loader):
''', '''def _module_name(path):
    parts = path.relative_to(_ROOT).with_suffix('').parts
    return '.'.join(parts[:-1] if parts[-1] == '__init__' else parts)


class _PinnedLoader(importlib.abc.Loader):
'''),
    (_SESSION, '''_BOOTSTRAPPED = False
_CREATED''', f'''_NAME = '{_NAME}'
_BOOTSTRAPPED = False
_CREATED'''),
    (_SESSION, f"self.bootstrap = sys.modules['{_NAME}']", 'self.bootstrap = sys.modules[_NAME]') ,
    (_SESSION, "intersection(sys.modules) - {'semantic_session'}", 'intersection(sys.modules) - {_NAME}'),
    (_SESSION, "expected = tuple((path.name, hashlib", "expected = tuple((path.relative_to(_ROOT).as_posix(), hashlib"),
    (_SESSION, "if fullname in self.sources and fullname != 'semantic_session':", 'if fullname in self.sources and fullname != _NAME:'),
    (_SESSION, '''            return importlib.util.spec_from_file_location(fullname, self.sources[fullname][0], loader=loader)
''', '''            source = self.sources[fullname][0]
            return importlib.util.spec_from_file_location(
                fullname, source, loader=loader,
                submodule_search_locations=[str(source.parent)] if source.name == '__init__.py' else None)
'''),
    (_SESSION, "sys.modules.get('semantic_session') is self.bootstrap", 'sys.modules.get(_NAME) is self.bootstrap'),
    (_SESSION, f"    sys.modules['{_NAME}'] = sys.modules[__name__]\n", '''    sys.modules[_NAME] = sys.modules[__name__]
    # Clients may use programs under tools/; crank_lang itself is always pinned.
    sys.path.append(str(_ROOT))
'''),
    (_SESSION, 'python -I -S semantic_session.py client.py [arguments ...]\nThe', 'python -I -S crank_lang/incremental/semantic_session.py client.py [arguments ...]\nThe'),
    (_SESSION, 'imports SemanticSession from semantic_session in', f'imports SemanticSession from {_NAME} in'),
    ('crank_lang/incremental/semantic_dependencies.py', '''tuple((path.name, _digest(path.read_bytes()))
                                            for path in sorted(ROOT.glob("*.py"))),''',
     '''tuple((path.relative_to(ROOT).as_posix(), _digest(path.read_bytes()))
                                            for path in sorted((ROOT / "crank_lang").rglob("*.py"))),'''),
    ('crank_lang/incremental/semantic_dependencies.py', 'adding/changing any root Python source is a', 'adding/changing any compiler Python source is a'),
    # Data files that were found beside the module that reads them.
    ('crank_lang/backends/c/emitted_c.py', '''# The C backend reads its runtime headers from beside its own source on every
# emission.''', '''# The C backend reads its runtime headers from runtime/c on every
# emission.'''),
    ('crank_lang/backends/c/emitted_c.py', '_BACKEND_DATA = Path(__file__).resolve().parents[3]', '_BACKEND_DATA = Path(__file__).resolve().parents[3] / "runtime" / "c"'),
    ('crank_lang/tooling/playground.py', '(ROOT/path[1:]).read_bytes()', '(ROOT/"runtime"/"js"/path[1:]).read_bytes()'),
    ('crank_lang/tooling/native_instruction_profile.py', '''    from crank_lang.backends.c.native_build import internal_function_symbol
''', '''    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))  # run by path, or loaded by a gate that measures another tree
    from crank_lang.backends.c.native_build import internal_function_symbol
'''),
    ('tools/task_submit_cost.c', '-I . tools/', '-I runtime/c tools/'),
    ('tools/interop_call_overhead.py', "'-I', ROOT,", "'-I', ROOT / 'runtime/c',"),
    # Source pins of the benchmark reports.
    *((f'tools/bench/{name}.py', _GLOBS, _NEW_GLOBS)
      for name in ('benchmark_config', 'benchmark_config_hashed', 'benchmark_config_arena')),
    ('tools/profiling/profile_config.py', "ROOT.glob('profile_config*.py')", "ROOT.glob('tools/profiling/profile_config*.py')"),
    ('tools/bench/benchmark_scalability.py', '''    for path in ROOT.glob('*.mjs'):
        if''', '''    for path in ROOT.glob('runtime/js/*.mjs'):
        if'''),
    ('tools/bench/benchmark_scalability.py', '''    for path in ROOT.glob('*.mjs'):
        shutil''', '''    for path in ROOT.glob('runtime/js/*.mjs'):
        shutil'''),
    ('tools/bench/benchmark_scalability.py', "| {'benchmark_scalability.py'}", "| {'tools/bench/benchmark_scalability.py'}"),
    ('tools/bench/benchmark_scalar_locals.py', "[*files, 'benchmark_scalar_locals.py']", "[*files, 'tools/bench/benchmark_scalar_locals.py']"),
    ('tools/bench/benchmark_borrowing.py', "source/borrowing_wasm_runner.mjs", "source/tools/bench/borrowing_wasm_runner.mjs"),
    ('tools/bench/benchmark_borrowing.py', "source/'borrowing_native_runner.c'", "source/'tools/bench/borrowing_native_runner.c'"),
    ('tools/bench/benchmark_programs.py', '''    sources += [ROOT / (m + '.py') for m in (
        'affine', 'backend', 'backend_access', 'backend_cleanup', 'backend_layouts', 'backend_ops',
        'backend_sequence', 'benchmark_programs', 'compiler_data', 'direct_wasm', 'direct_wasm_io', 'direct_wasm_memory',
        'enum_lowering', 'frontend', 'ir', 'liveness', 'modules', 'origins', 'ownership', 'runtime',
        'uni', 'wasm_abi', 'wasm_allocator', 'wasm_binary', 'wasm_numeric')]
''', '''    sources += [ROOT / 'crank.py', Path(__file__).resolve(), *(ROOT / 'crank_lang').rglob('*.py')]
'''),
    ('scripts/check_wasmtime.py', "sorted(root.glob('*.py')) + sorted((root / 'core').glob('*.crk')) + sorted(root.glob('c_*runtime*.h'))",
     "sorted(root.glob('crank_lang/**/*.py')) + sorted((root / 'core').glob('*.crk')) + sorted(root.glob('runtime/c/c_*runtime*.h'))"),
    ('scripts/bench_cachegrind.py', '''    from tools.bench import benchmark_programs as bp  # the tree's own harness, compiler and ports
''', '''    # The tree's own harness, compiler and ports; before the packages it lay in the root.
    if (tree / 'tools' / 'bench').is_dir():
        from tools.bench import benchmark_programs as bp
    else:
        bp = importlib.import_module('benchmark_programs')
'''),
    ('scripts/bench_cachegrind.py', 'from fractions import Fraction\nimport json', 'from fractions import Fraction\nimport importlib\nimport json'),
    ('tools/bench/config_arena_counters.py', '''    from tools.checks.conformance import checked
    from crank_lang.interpreter.runtime import Interpreter
''', '''    if (root / 'crank_lang').is_dir():
        from tools.checks.conformance import checked
        from crank_lang.interpreter.runtime import Interpreter
    else:  # a tree from before the packages
        checked = importlib.import_module('conformance').checked
        Interpreter = importlib.import_module('runtime').Interpreter
'''),
    ('tools/bench/config_arena_counters.py', 'import argparse\nimport json', 'import argparse\nimport importlib\nimport json'),
    # The change gate: path patterns, and base trees with the old layout.
    (_CHANGED, '''FRONTEND = ('frontend.py', 'modules.py', 'ir.py', 'ir_verify.py', 'ownership.py', 'liveness*.py',
            'origins.py', 'affine.py', 'arena_provenance.py', 'enum_lowering.py', 'error_handlers.py', 'range_loops.py', 'generic_*.py',
            'function_effects.py', 'allocator_effects.py', 'native_callback_effects.py',
            'key_policies.py', 'checked_dependencies.py', 'compiler_data.py', 'immutable_ir.py',
            'compiler_profile.py', 'crank.py', 'crank')
SESSION = ('semantic_*.py', 'incremental_functions.py', 'resolver_freshness.py',
           'generic_compact_replay.py', 'liveness_sidecar.py', 'benchmark_semantic_session.py',
           'benchmark_scalability.py')
C_BACKEND = ('backend*.py', 'emitted_c.py', 'native_build.py', 'c_*.h', 'uni_allocator_provider.h')
DIRECT = ('direct_wasm*.py', 'wasm_*.py', 'wasm-*.mjs', 'wasm_instruction_profile.mjs')
''', '''FRONTEND = ('crank_lang/frontend/*', 'crank_lang/semantics/*', 'crank_lang/ir/*',
            'crank_lang/incremental/checked_dependencies.py', 'crank_lang/incremental/generic_compact_replay.py',
            'crank_lang/incremental/liveness_sidecar.py', 'crank_lang/tooling/compiler_profile.py', 'crank.py', 'crank')
SESSION = ('crank_lang/incremental/*', 'tools/bench/benchmark_semantic_session.py',
           'tools/bench/benchmark_scalability.py')
C_BACKEND = ('crank_lang/backends/c/*', 'crank_lang/backends/shared/backend_*.py', 'runtime/c/*')
DIRECT = ('crank_lang/backends/direct_wasm/*', 'runtime/js/*', 'tools/profiling/wasm_instruction_profile.*')
'''),
    (_CHANGED, '''CONFIG = ('benchmark_config_arena*.py', 'config_arena_counters.py',''',
     '''CONFIG = ('tools/bench/benchmark_config_arena*.py', 'tools/bench/config_arena_counters.py','''),
    (_CHANGED, '''PROGRAMS = ('direct_wasm*.py', 'backend*.py', 'core/*', 'examples/*', 'benchmarks/programs/*', 'applications/log_summary/*.crk',
            'benchmark_programs*.py', 'benchmark_programs_wasm.mjs', 'wasm_instruction_profile.py',
            'native_instruction_profile.py', 'tools/icount.c', 'tools/isample.c')
''', '''PROGRAMS = ('crank_lang/backends/direct_wasm/direct_wasm*.py', 'crank_lang/backends/c/backend.py',
            'crank_lang/backends/shared/backend_*.py', 'core/*', 'examples/*', 'benchmarks/programs/*',
            'applications/log_summary/*.crk', 'tools/bench/benchmark_programs*', 'tools/profiling/wasm_instruction_profile.py',
            'crank_lang/tooling/native_instruction_profile.py', 'tools/icount.c', 'tools/isample.c')
'''),
    (_CHANGED, '''    _run([sys.executable, '-I', '-S', tree / 'semantic_session.py', tree / 'benchmark_semantic_session.py',
''', '''    _run([sys.executable, '-I', '-S', in_tree(tree, 'crank_lang/incremental/semantic_session.py'),
          in_tree(tree, 'tools/bench/benchmark_semantic_session.py'),
'''),
    (_CHANGED, '    helper.write_text(INSN_HELPER)\n', '    helper.write_text(for_tree(INSN_HELPER, tree))\n'),
    (_CHANGED, '    helper.write_text(_helper(MAIN_HELPER))\n', '    helper.write_text(for_tree(_helper(MAIN_HELPER), tree))\n'),
    (_CHANGED, '    helper.write_text(NATIVE_HELPER)\n', '    helper.write_text(for_tree(NATIVE_HELPER, tree))\n'),
    (_CHANGED, '    helper.write_text(_helper(PROGRAM_HELPER))\n', '    helper.write_text(for_tree(_helper(PROGRAM_HELPER), tree))\n'),
    (_CHANGED, "    (work / 'throughput_helper.py').write_text(THROUGHPUT_HELPER)\n",
     "    (work / 'throughput_helper.py').write_text(for_tree(THROUGHPUT_HELPER, tree))\n"),
    (_CHANGED, "run = profile.run_main(binary, case.data, runtime=tree / 'wasm-runtime.mjs')", 'run = profile.run_main(binary, case.data, runtime=tree_runtime(tree))'),
    (_CHANGED, "                           runtime=tree / 'wasm-runtime.mjs')\n", '                           runtime=tree_runtime(tree))\n'),
    (_CHANGED, "MAIN_COUNTS = r'''\n", '''MAIN_COUNTS = r\'\'\'
def tree_runtime(tree):
    """The measured tree's own JavaScript host; old trees keep it in the root."""
    return next(path for path in (tree / 'runtime/js/wasm-runtime.mjs', tree / 'wasm-runtime.mjs') if path.exists())


'''),
    (_CHANGED, "_run([sys.executable, 'benchmark_config_arena_ab.py', 'run',", "_run([sys.executable, in_tree(cand_tree, 'tools/bench/benchmark_config_arena_ab.py'), 'run',"),
    (_CHANGED, '''sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
''', '''sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench.tree_layout import for_tree, in_tree
'''),
    (_ARENA_AB, '''from tools.bench import config_arena_counters as counters
''', '''from tools.bench import config_arena_counters as counters
from tools.bench.tree_layout import in_tree
'''),
    (_ARENA_AB, "str(tree / 'tools/bench/benchmark_programs_wasm.mjs')", "str(in_tree(tree, 'tools/bench/benchmark_programs_wasm.mjs'))"),
    (_ARENA_AB, '''def changed_sources(snapshots, trees=None, unreached=None):
''', '''def present_names(sources):
    """sources with a shared file of an old tree under its present path."""
    if any(name.startswith('crank_lang/') for name in sources):
        return sources
    moved = {Path(name).name: name for name in SHARED if name.startswith(('runtime/', 'tools/'))}
    return {moved.get(name, name): digest for name, digest in sources.items()}


def shared_text(tree, name):
    """A shared file with its imports spelled by file name, so that moving a file changes nothing."""
    return re.sub(r"""(['"])\\.\\.?/[^'"]*?([\\w-]+\\.mjs)\\1""", r'\\1./\\2\\1', in_tree(tree, name).read_text())


def changed_sources(snapshots, trees=None, unreached=None):
'''),
    (_ARENA_AB, "    base, candidate = (snapshots[v]['sources'] for v in VARIANTS)\n    for name in SHARED:",
     "    base, candidate = (present_names(snapshots[v]['sources']) for v in VARIANTS)\n    for name in SHARED:"),
    (_ARENA_AB, '''        texts = (tuple((trees[v] / name).read_text() for v in VARIANTS)
                 if name in base and name in candidate and trees is not None else None)
''', '''        texts = (tuple(shared_text(trees[v], name) for v in VARIANTS)
                 if name in base and name in candidate and trees is not None else None)
        if texts and texts[0] == texts[1]:
            continue
'''),
    (_ARENA_AB, '''            others = [(trees[v] / other).read_text() for v in VARIANTS for other in SHARED
                      if other not in (IMPORTS_ONLY, WORKLOAD) and (trees[v] / other).exists()]
''', '''            others = [shared_text(trees[v], other) for v in VARIANTS for other in SHARED
                      if other not in (IMPORTS_ONLY, WORKLOAD) and in_tree(trees[v], other).exists()]
'''),
    ('README.md', '''## Documentation

''', '''## Repository map

| Path | Contents |
| --- | --- |
| `crank`, `crank.py` | The command line; run `./crank` |
| `crank_lang/` | The compiler: `frontend`, `semantics`, `ir`, `backends` (`c`, `direct_wasm`, `shared`), `incremental`, `interpreter`, `tooling` |
| `base/`, `core/` | The library: `base:` is freestanding, `core:` needs a host |
| `runtime/` | What compiled programs run on: C headers in `c`, JavaScript hosts in `js` |
| `examples/`, `applications/`, `selfhost/` | Programs written in Crank |
| `tests/` | Unit tests (`test_*.py`) and the program corpus (`pass`, `reject`, `trap`, `exit`) |
| `tools/` | Developer programs: `bench`, `profiling` and `checks` (conformance, fuzzing) |
| `benchmarks/` | Benchmark programs, ports to other languages and archived results |
| `scripts/` | CI and release scripts |
| `docs/` | Everything else in writing; start at the [index](docs/README.md) |

## Documentation

- [Index of all documents](docs/README.md)
'''),
    # Tests that name compiler files.
    ('tests/test_bench_changed.py', "('semantic_session.py',)", "('crank_lang/incremental/semantic_session.py',)"),
    ('tests/test_bench_changed.py', "('direct_wasm_memory.py',)", "('crank_lang/backends/direct_wasm/direct_wasm_memory.py',)"),
    ('tests/test_bench_changed.py', "('backend_ops.py',)", "('crank_lang/backends/shared/backend_ops.py',)"),
    ('tests/test_bench_changed.py', "['frontend.py', 'backend.py', 'core/map.crk']",
     "['crank_lang/frontend/frontend.py', 'crank_lang/backends/c/backend.py', 'core/map.crk']"),
    ('tests/test_bench_changed.py', "('frontend.py',)", "('crank_lang/frontend/frontend.py',)"),
    ('tests/test_bench_changed.py', '''            # The profiler imports the measured tree's wasm_binary.
            (tree / 'wasm_binary.py').symlink_to(bench_changed.ROOT / 'crank_lang/backends/direct_wasm/wasm_binary.py')
''', ''),
    ('tests/test_borrowing_benchmark.py', '''for name in ('tools/bench/borrowing_wasm_runner.mjs','runtime/js/wasm-runtime.mjs'):shutil.copy2(b.ROOT/name,source/name)
''', '''for name in ('tools/bench/borrowing_wasm_runner.mjs','runtime/js/wasm-runtime.mjs'):
                (source/name).parent.mkdir(parents=True);shutil.copy2(b.ROOT/name,source/name)
'''),
    ('tests/test_config_arena_ab.py', '''                trees[variant].mkdir()
''', '''                (trees[variant] / 'runtime/js').mkdir(parents=True)
''', 2),
    ('tests/test_semantic_session.py', '''        compiler.mkdir()
        for path in ROOT.glob('*.py'):
            shutil.copyfile(path, compiler / path.name)
''', '''        shutil.copytree(ROOT / 'crank_lang', compiler / 'crank_lang', ignore=shutil.ignore_patterns('__pycache__'))
        for folder in ('base', 'core', 'runtime'):
            (compiler / folder).symlink_to(ROOT / folder)
'''),
    ('tests/test_semantic_session.py', "Path(semantic_session.__file__).parent / 'ir.py'", "Path(semantic_session.__file__).parents[1] / 'ir/ir.py'"),
    ('tests/test_bounded_memory.py', "('direct_wasm' if engine == 'direct' else 'backend')",
     "('crank_lang.backends.direct_wasm.direct_wasm' if engine == 'direct' else 'crank_lang.backends.c.backend')"),
    ('tests/test_freestanding_profile.py', "('direct_wasm' if engine == 'direct' else 'backend')",
     "('crank_lang.backends.direct_wasm.direct_wasm' if engine == 'direct' else 'crank_lang.backends.c.backend')"),
    ('tests/test_emitted_c_bundle_reuse.py', r"""r'"([\w.]+\.h)"\)""", r"""r'"runtime/c/([\w.]+\.h)"\)"""),
    ('tests/test_emitted_c_bundle_reuse.py', "Path(modules.__file__).parent / 'core'", "Path(modules.__file__).parents[2] / 'core'"),
    ('tests/test_emitted_c_reuse.py', "__import__('modules')", "__import__('crank_lang.frontend.modules', fromlist=['*'])"),
    ('tests/test_emitted_c_reuse.py', "__import__('ir')", "__import__('crank_lang.ir.ir', fromlist=['*'])"),
    ('tests/test_resolver_freshness.py', "str(self.builtin / 'modules.py')", "str(self.builtin / 'crank_lang/frontend/modules.py')"),
]
