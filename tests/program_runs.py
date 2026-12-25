"""Many runs of one program without compiling it, or starting an engine, again for each of them."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, error_messages
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter, Result
from crank_lang.ir.ir import lower_with_native_evidence

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tests" / "support" / "wasm-runs.mjs"


def crank_here(*words, folder=ROOT, given=b""):
    """`crank WORDS` run in folder by this process, without starting Python and loading the compiler again.

    Not `crank test`: it forks, and the end of such a copy of this process would remove
    the temporary folders of the tests."""
    assert words[0] != "test", "start a process for crank test"
    import crank
    words = [str(word) for word in words]
    streams = [io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", write_through=True) for data in (given, b"", b"")]
    with contextlib.chdir(folder), patch.multiple(sys, stdin=streams[0], stdout=streams[1], stderr=streams[2]):
        try: status = crank.main(words)
        except SystemExit as ended: status = ended.code
    output, said = (stream.buffer.getvalue().decode() for stream in streams[1:])
    return subprocess.CompletedProcess(["crank", *words], status or 0, output, said)


class Interpreted:
    """The program as `crank run` runs it, with a new interpreter for each run."""

    def __init__(self, path, steps):
        _, checker, diagnostics, _ = compile_path(path)
        assert not diagnostics, diagnostics
        checker.program_only = True  # as the command does
        self.program, self.evidence = lower_with_native_evidence(checker)
        self.steps = steps

    def run(self, words=(), given=b"", folder="."):
        """(status, standard output, standard error) of one run in folder."""
        output, said, source = [], io.TextIOWrapper(io.BytesIO(), encoding="utf-8"), io.BytesIO(given)
        def emit(line): output.append(line.encode() + b"\n")
        machine = Interpreter(self.program, emit, self.steps, source.read, output.append, self.evidence)
        machine.stream_reader = source.read1
        machine.program_args = [os.fsencode(word) for word in words]
        status = 0
        with contextlib.chdir(folder), patch.object(sys, "stderr", said):
            try: value = machine.run()
            except Fault as fault:
                status = 1
                print(fault.diagnostic.message, file=said)
            else:
                if isinstance(value, Result):
                    if value.error is None: value = value.value
                    else:
                        messages = error_messages(self.program.records, self.program.functions["main"].attrs["return"])
                        emit(value.error if messages is None else messages[value.error.tag - 1])
                        value = 1
                if isinstance(value, int): status = value
        said.flush()
        return status, b"".join(output), said.buffer.getvalue()


class WasiRuns:
    """A WASI command module, compiled once by the wasmtime package for all runs. See check_wasi.wasi_command."""

    def __init__(self, module):
        import wasmtime
        self.wasmtime, self.name, self.engine = wasmtime, str(module), wasmtime.Engine()
        self.module = wasmtime.Module.from_file(self.engine, self.name)
        self.linker = wasmtime.Linker(self.engine)
        self.linker.define_wasi()

    def run(self, words=(), given=b"", folder="."):
        """(status, standard output, standard error) of one run that sees folder as its directory."""
        wasmtime = self.wasmtime
        with tempfile.TemporaryDirectory() as scratch, wasmtime.Store(self.engine) as store:
            stdin, stdout, stderr = (Path(scratch) / name for name in ("in", "out", "err"))
            stdin.write_bytes(given)
            stdout.touch()
            stderr.touch()
            config = wasmtime.WasiConfig()
            config.argv = [self.name, *map(str, words)]
            config.stdin_file, config.stdout_file, config.stderr_file = map(str, (stdin, stdout, stderr))
            config.preopen_dir(str(folder), ".")
            store.set_wasi(config)
            status = 0
            try: self.linker.instantiate(store, self.module).exports(store)["_start"](store)
            except wasmtime.ExitTrap as ended: status = ended.code
            return status, stdout.read_bytes(), stderr.read_bytes()


def wasm_runs(module, inputs, node="node"):
    """(status, output, whether all input was read) of a Wasm program for each input, each in an instance of its own."""
    sizes = json.dumps([len(data) for data in inputs])
    run = subprocess.run([node, "--no-wasm-lazy-compilation", RUNNER, module, sizes], input=b"".join(inputs), capture_output=True, timeout=300)
    if run.returncode: raise RuntimeError(run.stderr.decode(errors="replace"))
    head, _, output = run.stdout.partition(b"\n")
    answers, at = [], 0
    for status, size, whole in json.loads(head):
        answers.append((status, output[at:at + size], whole))
        at += size
    assert (len(answers), at) == (len(inputs), len(output))
    return answers
