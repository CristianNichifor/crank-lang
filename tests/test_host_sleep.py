"""Refused clocks, deterministic early wakes and no callbacks for nonpositive spans."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = """fn main(host: Host) {
    let clock = time.monotonic(host)
    time.sleep(time.test_clock(), time.from_seconds(3))
    time.sleep(clock, time.from_nanos(-1))
    time.sleep(clock, time.from_nanos(0))
    time.sleep(clock, time.from_nanos(15))
}
"""
NODE = r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
const { instantiate } = await import(pathToFileURL(process.argv[2]));
const bytes = readFileSync(process.argv[1]);
const wasi = process.argv[3] === 'wasi';
for (const mode of ['ok', 'refused', ...(wasi ? ['count', 'event', 'tag', 'missing'] : ['async'])]) {
  const ticks = [20n, 25n, 35n];
  const sleeps = [];
  let guest;
  const exited = {};
  if (wasi) {
    const view = () => new DataView(guest.exports.memory.buffer);
    const host = {
      fd_write() { throw Error('write'); }, fd_read() { throw Error('read'); },
      proc_exit(status) { assert.equal(status, 0); throw exited; },
      clock_time_get(id, precision, out) {
        assert.equal(id, 1);
        view().setBigUint64(out, ticks.shift(), true);
        return 0;
      },
      poll_oneoff(input, event, count, done) {
        assert.equal(count, 1);
        const data = view();
        sleeps.push(data.getBigUint64(input + 24, true));
        const fault = sleeps.length === 2 ? mode : 'ok';
        if (fault === 'refused') return 76;
        if (fault === 'missing') return 0;
        data.setUint32(done, fault === 'count' ? 0 : 1, true);
        data.setUint16(event + 8, fault === 'event' ? 76 : 0, true);
        data.setUint8(event + 10, fault === 'tag' ? 1 : 0);
        data.setUint8(event + 11, 255); // Unspecified padding.
        return 0;
      },
    };
    guest = (await WebAssembly.instantiate(bytes, { wasi_snapshot_preview1: host })).instance;
  } else {
    guest = await instantiate(bytes, undefined, {
      monotonic_ns() { return ticks.shift(); },
      sleep_ns(n) {
        sleeps.push(n);
        if (sleeps.length === 2 && mode === 'refused') throw Error('refused');
        if (sleeps.length === 2 && mode === 'async') return Promise.resolve();
      },
    });
  }
  const run = () => {
    try { return wasi ? guest.exports._start() : guest.exports.uni_run(); }
    catch (error) { if (error !== exited) throw error; }
  };
  if (mode === 'ok') run();
  else assert.throws(run, wasi ? WebAssembly.RuntimeError : mode === 'async' ? /synchronous/ : /refused/);
  assert.deepEqual(sleeps, [15n, 10n]);
  assert.equal(ticks.length, mode === 'ok' ? 0 : 1);
}
"""

# Replace just the provider calls and make a trap observable without a core dump.
NATIVE = """
#include <stdio.h>
#include <stdlib.h>
#include <errno.h>
#include <time.h>
static int ticks, sleeps;
static int probe_clock(int id, struct timespec *out) {
    (void)id;
    if (getenv("DENY_CLOCK")) return -1;
    if (ticks > 2) exit(70);
    out->tv_sec = 0;
    out->tv_nsec = (int[]){20,25,35}[ticks++];
    return 0;
}
static int probe_sleep(const struct timespec *wait, struct timespec *rest) {
    if (getenv("DENY_WAIT")) { errno = EPERM; return -1; }
    if (sleeps > 2 || wait->tv_sec || wait->tv_nsec != (int[]){15,13,10}[sleeps++]) exit(71);
    if (sleeps == 1) { *rest = *wait; rest->tv_nsec -= 2; errno = EINTR; return -1; }
    return 0;
}
"""


class HostSleep(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'sleep.crk'
        self.source.write_text(PROGRAM)

    def test_interpreter(self):
        _, checker, diagnostics, _ = compile_path(self.source)
        self.assertFalse(diagnostics)
        ir = lower(checker)
        for denied in (False, True):
            vm = Interpreter(ir)
            vm.monotonic_ns = Mock(side_effect=[20, 25, 35])
            vm.sleep_ns = Mock(side_effect=[None, PermissionError() if denied else None])
            if denied:
                with self.assertRaisesRegex(Fault, 'Host clock operation failed'):
                    vm.run()
            else:
                vm.run()
            self.assertEqual([row.args[0] for row in vm.sleep_ns.call_args_list], [15, 10])

    def build(self, target, *flags):
        out = self.root / ('-'.join((target, *flags)))
        subprocess.run([sys.executable, ROOT / 'crank', 'build', self.source, '-o', out,
                        '--target', target, *flags], check=True, stdout=subprocess.PIPE, timeout=90)
        return out

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_wasm(self):
        for backend in ('direct', 'clang'):
            for wasi in (False, True):
                with self.subTest(backend=backend, wasi=wasi):
                    out = self.build('wasm', '--wasm-backend', backend, *(['--wasi'] if wasi else []))
                    subprocess.run(['node', '--input-type=module', '-e', NODE, out / 'module.wasm',
                                    ROOT / 'runtime/js/wasm-runtime.mjs', 'wasi' if wasi else 'env'],
                                   timeout=15, check=True)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_rejected_clock_promises_do_not_escape_the_host(self):
        self.source.write_text("""fn main(host: Host) {
    let clock = time.monotonic(host)
    let now = time.now(clock)
    let wall = time.since_epoch(clock)
}
""")
        out = self.build('wasm', '--wasm-backend', 'direct')
        subprocess.run(['node', '--unhandled-rejections=strict', '--input-type=module', '-e', """
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
const { instantiate } = await import(pathToFileURL(process.argv[2]));
const bytes = readFileSync(process.argv[1]);
for (const name of ['monotonic_ns', 'wall_ns']) {
  const guest = await instantiate(bytes, undefined, {
    [name]: () => Promise.reject(Error('refused')),
  });
  assert.throws(() => guest.exports.uni_run(), /synchronous/);
}
await new Promise(resolve => setImmediate(resolve));
""", out / 'module.wasm', ROOT / 'runtime/js/wasm-runtime.mjs'], timeout=15, check=True)

    @unittest.skipUnless(shutil.which('zig'), 'needs Zig for Windows headers and Clang')
    def test_windows_clock_compiles_with_strict_warnings(self):
        # If QueryPerformanceCounter fails, the trap must end the path before
        # the conversion reads the frequency skipped by short-circuiting.
        probe = self.root / 'clock.c'
        probe.write_text('#include "c_runtime.h"\nuni_i64 now(void) { return uni_monotonic_ns(); }\n')
        subprocess.run(['zig', 'cc', '-target', 'x86_64-windows-gnu', '-std=c11',
                        '-Wall', '-Wextra', '-Werror', '-I', ROOT / 'runtime/c', '-c', probe,
                        '-o', self.root / 'clock.obj'], check=True, timeout=60)

    @unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('clang'), 'Linux Clang provider probe')
    def test_native(self):
        import os
        out = self.build('native')
        source = (out / 'module.c').read_text()
        source = source.replace('clock_gettime(CLOCK_MONOTONIC,', 'probe_clock(CLOCK_MONOTONIC,')
        source = source.replace('nanosleep(&wait,', 'probe_sleep(&wait,').replace('__builtin_trap();', 'exit(72);')
        probe = out / 'probe.c'
        probe.write_text(NATIVE + source)
        binary = out / 'probe'
        subprocess.run(['clang', '-std=c11', '-O2', probe, '-o', binary, '-lm'], check=True, timeout=30)
        for denied in ('', 'DENY_CLOCK', 'DENY_WAIT'):
            env = dict(os.environ)
            if denied: env[denied] = '1'
            result = subprocess.run([binary], env=env, timeout=5)
            self.assertEqual(result.returncode, 72 if denied else 0)
