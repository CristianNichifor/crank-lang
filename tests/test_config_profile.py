"""Semantic controls for the native parser profiling variants."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tools.profiling import profile_config_native
from tools.profiling import profile_config_reference
from tests.test_config_program import oracle, summary


class ConfigProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.programs = {}
        for backend, module in [('unified', profile_config_native), ('c', profile_config_reference)]:
            folder = Path(temp.name) / backend
            folder.mkdir()
            manifest = module.prepare(folder, {'clang': shutil.which('clang')})
            cls.programs[backend] = manifest['executables']

    def check_run(self, backend, mode, wire, expected):
        path = self.programs[backend][mode]
        run = subprocess.run([path], input=wire, capture_output=True, timeout=30)
        self.assertEqual((run.returncode, run.stdout), expected, run.stderr)
        if mode in ('baseline', 'no_duplicates'):
            self.assertEqual(run.stderr, b'')
            return
        profile = json.loads(run.stderr)
        self.assertEqual(profile['backend'], backend)
        self.assertEqual(profile['mode'], mode)
        if mode == 'phases':
            self.assertEqual(profile['counters'], {})
            self.assertEqual(set(profile['phase_ns']), {'input', 'utf8', 'duplicates', 'fields', 'growth'})
            for ns in profile['phase_ns'].values():
                self.assertIs(type(ns), int)
                self.assertGreaterEqual(ns, 0)
        else:
            self.assertEqual(profile['phase_ns'], {})
        return profile

    def test_duplicates_and_short_circuit_order(self):
        wire = b'd=""\n[A]\nk="one"\n[B]\nk="two"\n[A]\nz="three"\n'
        entries = [(b'', b'd', b''), (b'A', b'k', b'one'),
                   (b'B', b'k', b'two'), (b'A', b'z', b'three')]
        duplicate = wire + b'k="last"'
        # The fifth entry matches the second: there are two extra visits
        # and just one extra key comparison before the early return.
        for backend in self.programs:
            for data, visits, comparisons in [(wire, 6, 1), (duplicate, 8, 2)]:
                with self.subTest(backend=backend, visits=visits):
                    expected = oracle(data)
                    self.check_run(backend, 'baseline', data, expected)
                    self.check_run(backend, 'phases', data, expected)
                    counters = self.check_run(backend, 'counters', data, expected)['counters']
                    self.assertEqual(counters['prior_entry_visits'], visits)
                    self.assertEqual(counters['key_comparisons'], comparisons)
                    accepted = entries if data == wire else entries + [(b'A', b'k', b'last')]
                    self.check_run(backend, 'no_duplicates', data, summary(accepted))

    def test_input_growth_before_invalid_utf8(self):
        # Native unified input starts with a 1 MiB slab; the reference grows from 4096.
        slab = 1024 * 1024
        doubling = [4096 << i for i in range(10)]
        for size, reference, unified in [(4095, [4096], [slab]), (4096, [4096, 8192], [slab]),
                                         (8192, [4096, 8192, 16384], [slab]),
                                         (slab, doubling, [slab, 2 * slab])]:
            wire = b'#' + bytes(size - 2) + b'\xff'
            for backend in self.programs:
                with self.subTest(size=size, backend=backend):
                    capacities = unified if backend == 'unified' else reference
                    profile = self.check_run(backend, 'counters', wire, oracle(wire))
                    counters = profile['counters']
                    self.assertEqual(counters['prior_entry_visits'], 0)
                    self.assertEqual(counters['key_comparisons'], 0)
                    if backend == 'unified':
                        # Full slabs trigger growth before the next EOF read.
                        self.assertEqual(counters['input_growth_copied_bytes'], sum(capacities[:-1]))
                        self.assertEqual(counters['allocation_requested_bytes'], sum(capacities))
                        self.assertEqual(counters['allocation_successes'], len(capacities))
                        self.assertEqual(counters['frees'], len(capacities))
                    else:
                        self.assertEqual(counters['allocation_requests'], 0)
                        self.assertEqual(counters['reallocation_requests'], len(capacities))
                        self.assertEqual(counters['reallocation_requested_bytes'], sum(capacities))
                        self.assertEqual(counters['input_growth_copied_bytes'], 0)
                        self.assertEqual(counters['frees'], 1)

    def test_explicit_copies_and_zero_length_allocation(self):
        wire = b'a="AB\\t"'
        for backend in self.programs:
            with self.subTest(backend=backend):
                counters = self.check_run(backend, 'counters', wire, oracle(wire))['counters']
                self.assertEqual(counters['frees'], 4)  # input, key, value, entry table
                if backend == 'unified':
                    # The empty section requests zero bytes from uni_allocate.
                    self.assertEqual(counters['allocation_requests'], 5)
                    self.assertEqual(counters['malloc_calls'], 4)
                    self.assertEqual(counters['allocation_successes'], 4)
                    self.assertEqual(counters['memcpy_requested_bytes'], 3)  # decoded value
                else:
                    self.assertEqual(counters['allocation_requests'], 3)
                    self.assertEqual(counters['reallocation_requests'], 1)  # input slab
                    self.assertEqual(counters['memcpy_requested_bytes'], 1)  # key only
                    self.assertEqual(counters['decoded_value_bytes'], 3)
                    self.assertEqual(counters['entry_growth_copied_bytes'], 0)


class ConfigNativeAnchorTests(unittest.TestCase):
    def test_native_profile_preserves_the_program_startup(self):
        for watch in (False, True):
            with self.subTest(watch=watch):
                emitter = profile_config_native.CBackend(profile_config_native.checked(profile_config_native.PROGRAM))
                emitter.watch_stack = watch
                source, _ = emitter.generate()
                startup = ("UNI_WATCH_MAIN(0); " if watch else "")
                startup += "\n#ifdef UNI_ALLOC_PROFILE\n    if (atexit(uni_alloc_profile_dump)) return 1;\n#endif\n"
                startup += "\n#ifdef _WIN32\n    uni_binary_stdio();\n#endif\n"
                variants = profile_config_native.derive_sources(emitter, source)
                for mode in ('counters', 'phases'):
                    wrapper = "int main(void) { " + startup + "int status = uni_run(); config_profile_report(); return status; }"
                    self.assertEqual(variants[mode].count(wrapper), 1)
                malformed = source.replace("    uni_binary_stdio();\n", "    uni_binary_stdio( );\n", 1)
                with self.assertRaisesRegex(ValueError, 'native main wrapper: expected 1 generated C anchors, found 0'):
                    profile_config_native.derive_sources(emitter, malformed)

    def test_native_profile_requires_exact_readonly_prior_entry_anchor(self):
        emitter = profile_config_native.CBackend(profile_config_native.checked(profile_config_native.PROGRAM))
        source, _ = emitter.generate()
        profile_config_native.derive_sources(emitter, source)
        parse = profile_config_native.function_region(source, profile_config_native.function_symbol(
            emitter, 'benchmarks/config/config_linear.crk', 'parse'))
        loop = profile_config_native.duplicate_region(source, parse)[0]
        self.assertEqual(loop[0].count('const '), 1)
        changed = source[:loop.start()] + loop[0].replace('const ', '', 1) + source[loop.end():]
        with self.assertRaisesRegex(ValueError, 'borrowed prior-entry loop: expected 1 generated C anchors, found 0'):
            profile_config_native.derive_sources(emitter, changed)
