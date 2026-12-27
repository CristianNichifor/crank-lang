# Install a local Crank toolchain

Start in a trusted, complete Git checkout. Choose a **new directory** under
an existing parent you control, outside the checkout. The installer takes
the current commit from local Git. It excludes uncommitted changes, build
outputs and the Git database. It leaves shell startup files alone.

On Linux or macOS, run these commands from the repository root.

```sh
python3 scripts/install.py "$HOME/crank-local"
export PATH="$HOME/crank-local:$PATH"
cd "$HOME"
crank --help
crank --version
crank --explain E172
cat "$HOME/crank-local/REVISION"
```

On Windows, run these commands in PowerShell.

```powershell
python scripts/install.py "$HOME\crank-local"
Set-Location $HOME
python "$HOME\crank-local\crank" --help
python "$HOME\crank-local\crank" --version
python "$HOME\crank-local\crank" --explain E172
Get-Content "$HOME\crank-local\REVISION"
```

For faster first launches or a read-only installation, add
`--prewarm-bytecode` to the installer command. For example, run
`python3 scripts/install.py --prewarm-bytecode "$HOME/crank-local"` on
Linux or macOS. This spends extra time and disk space at installation to
build a Python bytecode cache. The default installation ships source only.

Use the same Python interpreter for installation and execution to benefit
from the cache. Python checks the source hash before using each cached
module. A different cache tag or an optimized Python run can require
compiling the source again. The cache is part of the trusted installation.
Keep the directory writable only by trusted users.

The installation contains the Python compiler, both launchers, the bundled
`base:` and `core:` modules, runtimes, tools, examples and licenses.
Keep Python available. Native builds require a working Clang toolchain.
Testing all four engines also requires the Clang Wasm toolchain and Node.
The installer does not install these prerequisites. Run repository checks
such as `crank verify` in the checkout, where the test corpus lives.

## Try a project elsewhere

In a separate project directory, save the following as `main.crk`.

```crk test
import "core:option"

fn answer() -> i32 {
    let value = option.Option(i32).Some(42)
    match value {
        option.Option.Some(n) { return n }
        option.Option.None { return 0 }
    }
}

fn main() { print(answer()) }

test "answer" { assert_equal(answer(), 42) }
```

```sh
crank check main.crk
crank run main.crk
crank build main.crk --target native -o out
crank test main.crk --backend all
```

On Windows, replace `crank` in each command with
`python "$HOME\crank-local\crank"`. The run prints `42`.

## Check workspace rebuilds

From the checkout, run the installed workspace smoke test with the native
Clang toolchain available.

```sh
python3 -m unittest -v tests.test_local_install.LocalInstallTests.test_installed_workspace_uses_member_entries_and_native_limits
```

On Windows, use `python` in place of `python3`. The test moves the installed
toolchain, builds both workspace members in a separate temporary directory
and runs the native executables. It then changes an imported file, rebuilds
into the same directory and repeats the check after restoring the file.

## Check the installed tools

The installation includes the Unicode tables and their
[license](../../LICENSE-UNICODE). Keep `LICENSE-UNICODE` with the toolchain.
Both debugger adapters ship under `tools/`. To try the
[Wasm debugger](wasm-debugging.md), start in a writable project directory
with Node and `llvm-dwarfdump` available. Run Python from the installation
so it finds the adapter. Keep the build outside the installation.

```sh
tool="$HOME/crank-local"
out="$PWD/debug-direct"
"$tool/crank" build "$tool/examples/function-values.crk" --target wasm --wasm-backend direct --dwarf -o "$out"
(cd "$tool" && python3 -m tools.wasm_debug "$out" -b function-values.crk:20)
```

At the stop, `print x` should show `x i32 = 3`. Type `quit` to exit.
For [native debugging on Linux](native-debugging.md), pass
`-x "$tool/tools/crank-gdb.py"` to a Python-enabled GDB.

## Move or upgrade

Move the whole directory together and adjust the command path. The launcher
locates the compiler and libraries relative to itself. For an upgrade, install
another commit in a fresh directory, compare the `REVISION` files and run
your project tests before changing your path. An existing destination,
including an empty directory or dangling link, is refused. Installation uses
temporary staging under the same parent. A failed copy leaves the destination
absent. To uninstall, remove your path entry and the dedicated directory
after checking that you have kept your own projects elsewhere.

See [Migrate a project between snapshots](migration.md) for a side-by-side
installation, a sample source rewrite and rollback steps.
