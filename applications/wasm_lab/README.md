# Orbit atlas

Build the interactive Julia set explorer from the repository root with Python,
Clang and wasm-ld available.

```sh
python3 applications/wasm_lab/build.py
```

Open `outputs/wasm-lab/index.html` directly in a modern browser. This single
file includes both WebAssembly builds. It works offline without a server or
package installation. Use `-o my-atlas.html` to choose another output file.

Choose a starting point, move either slider for the complex constant and
increase the iteration limit to see finer boundaries. **Reset** restores the
selected preset. **Save PNG** exports the current 1104 × 828 image. Switch
between Direct Wasm and Clang Wasm to compare the same view. The displayed
frame time includes rendering and is sensitive to browser warmup.

The page calls the freestanding Crank export `escape_step` once per pixel.
It applies z → z² + c and returns the first step outside the radius-two disk.
A return value of −1 means the orbit stayed inside through the chosen limit
(capped at 256 steps). The finite observation cannot prove that a point will
stay inside forever. The browser handles the palette, controls and PNG encoding.

Run the kernel checks and the Node test of the bundled page.

```sh
./crank fmt --check applications/wasm_lab/julia.crk
./crank test applications/wasm_lab/julia.crk --backend all
python3 -m unittest discover -s tests -p 'test_wasm_lab.py'
```

## Plugin acceptance

The page accepts only freestanding kernels with zero imports. Each bundled
kernel runs in its own instance and receives only five numbers per call.
The 256-step bound is enforced inside the supplied Crank code. It does
not limit execution time or memory for arbitrary replacement modules.

The Node test compares the two builds on a 96 × 72 canvas and substitutes
a module requesting `env.write`. The page reports the refused import before
instantiation and disables PNG export. A simulated canvas failure also
disables export. After restoring the kernel or canvas, a successful redraw
enables export again. The Crank tests request 1,000 steps for two orbits
that escape at steps 256 and 257 and expect 256 and −1 respectively.
