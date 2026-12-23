"""Exercise the actual inline application and its two freestanding modules offline."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / 'applications' / 'wasm_lab'

# Simulate a small canvas so even the full frame can be compared pixel for pixel.
CHECK = r"""
const assert = require('node:assert/strict');
const html = require('node:fs').readFileSync(process.argv[1], 'utf8');
const script = html.match(/<script>([\s\S]+?)<\/script>/)[1];
const elements = {shape: {selectedIndex: 0}, engine: {value: 'direct'}};
let frame;
const context = {
    createImageData: (w, h) => ({data: new Uint8ClampedArray(w*h*4)}),
    putImageData: image => {frame = Buffer.from(image.data)}
};
const canvas = {width: 96, height: 72, getContext: () => context};
const document = {
    querySelector: () => canvas,
    querySelectorAll: () => [],
    getElementById: key => elements[key] ??= {}
};
const load = new Function('document', script + '\nreturn {kernel,modules};');
const lab = load(document);
const first = frame;
assert.equal(first.length, 96*72*4);
assert.ok(elements.status.textContent.includes('still inside'));
elements.engine.value = 'clang';
elements.engine.onchange();
assert.deepEqual(frame, first);
elements.shape.selectedIndex = 3;
elements.shape.onchange();
assert.notDeepEqual(frame, first);
assert.equal(elements.real.value, 0);
for (const backend of ['direct', 'clang']) {
    const bytes = Buffer.from(lab.modules[backend], 'base64');
    assert.deepEqual(WebAssembly.Module.imports(new WebAssembly.Module(bytes)), []);
    const step = lab.kernel(backend);
    // For c = 0, the radius is squared at every iteration.
    for (let n = 0; n <= 256; n++) {
        const x = n / 128;
        let radius = x, expected = 0;
        while (radius <= 2 && expected < 64) {
            radius *= radius;
            expected++;
        }
        assert.equal(step(x, 0, 0, 0, 64), radius <= 2 ? -1 : expected);
    }
    assert.equal(step(0, 0, 1, 0, 3), 3);
    assert.equal(step(0, 0, 0.2501, 0, 1000), -1);
}

// A valid module importing env.write. Reject it before instantiation,
// including when the user switches engines after a successful frame.
const requesting = Buffer.from('0061736d01000000010401600000020d0103656e760577726974650000', 'hex');
assert.deepEqual(WebAssembly.Module.imports(new WebAssembly.Module(requesting)),
                 [{module: 'env', name: 'write', kind: 'function'}]);
elements.engine.value = 'direct';
const fresh = load(document);
const previous = frame;
const original = fresh.modules.clang;
fresh.modules.clang = requesting.toString('base64');
elements.engine.value = 'clang';
elements.engine.onchange();
assert.match(elements.status.textContent, /cannot import host capabilities/);
assert.equal(elements.save.disabled, true);
assert.equal(elements.measure.textContent, '');
assert.strictEqual(frame, previous);
fresh.modules.clang = original;
elements.engine.onchange();
assert.deepEqual(frame, previous);
assert.equal(elements.save.disabled, false);

// Failure to present a frame must not leave stale results marked as current.
const present = context.putImageData;
context.putImageData = () => { throw new Error('canvas lost'); };
elements.reset.onclick();
assert.equal(elements.status.textContent, 'Render failed. canvas lost');
assert.equal(elements.save.disabled, true);
context.putImageData = present;
elements.reset.onclick();
assert.match(elements.status.textContent, /still inside/);
assert.equal(elements.save.disabled, false);
"""


@unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang required')
class WasmLabTests(unittest.TestCase):
    def test_bundled_page(self):
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / 'lab.html'
            result = subprocess.run([sys.executable, LAB / 'build.py', '-o', page], cwd=folder,
                                    capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stderr)
            subprocess.run(['node', '-e', CHECK, page], cwd=folder, check=True, timeout=30)
