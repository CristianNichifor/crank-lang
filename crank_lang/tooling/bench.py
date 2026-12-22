"""One native release build, fresh process and bounded output for each sample."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as WaitTimeout
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from time import perf_counter_ns

from .project_entry import build_defaults, project_entry


LIMIT = 1024 * 1024


def _sample(command, readers, *, timeout=30):
    def read(pipe):
        data = pipe.read(LIMIT + 1)
        if len(data) > LIMIT:
            child.kill()
            raise ValueError(f"output exceeds {LIMIT} bytes per stream")
        return data

    start = perf_counter_ns()
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, cwd=Path(command[0]).parent) as child:
        streams = [readers.submit(read, pipe) for pipe in (child.stdout, child.stderr)]
        try:
            status = readers.submit(child.wait).result(timeout=timeout)
        except WaitTimeout:
            child.kill()
            child.wait()
            for future in streams:
                future.result()
            raise ValueError(f"benchmark exceeded {timeout} seconds") from None
        elapsed = perf_counter_ns() - start
        output = tuple(future.result() for future in streams)
        if status:
            raise ValueError(f"program exited with status {status}")
        return elapsed, output


def measure(command, repeat):
    samples = []
    with ThreadPoolExecutor(max_workers=3) as readers:
        for index in range(repeat):
            elapsed, output = _sample(command, readers)
            if index == 0:
                reference = output
            elif output != reference:
                raise ValueError(f"output differs from first execution at run {index + 1}")
            samples.append(elapsed)
    return dict(samples_ns=samples, min_ns=min(samples), backend="native", release=True,
                stdout_sha256=sha256(reference[0]).hexdigest(), stderr_sha256=sha256(reference[1]).hexdigest())


def bench_command(args):
    from crank_lang.backends.c.backend import build
    from crank_lang.backends.c.native_build import host_target
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.modules import compile_path, source_libraries
    from crank_lang.frontend.target_files import require_target
    from crank_lang.ir.ir import lower
    from crank_lang.semantics.host_uses import compute_library_uses

    try:
        if not 1 <= args.repeat <= 100:
            raise ValueError("--repeat must be between 1 and 100")
        path = Path(args.file) if args.file else project_entry(Path.cwd())
        profile, limit = build_defaults(path, "native", profile=args.profile, memory_limit=args.memory_limit)
        if profile == "freestanding":
            raise ValueError("bench requires a hosted or bounded native executable")
        _, checker, diagnostics, _ = compile_path(path, target="native")
        if diagnostics:
            d = diagnostics[0]
            raise ValueError(f"{d.code}: {d.message}")
        require_target(checker, "native", profile=profile)
        checker.native_only = checker.program_only = True
        checker.testing = checker.include_tests = False
        ir = lower(checker)
        if "main" not in ir.functions:
            raise ValueError("bench requires fn main")
        uses = compute_library_uses(ir, source_libraries(checker))
        denied = {name for group in uses.values() for name in group if name != "output"}
        if denied:
            raise ValueError("bench permits only output, found " + ", ".join(sorted(denied)))
        with tempfile.TemporaryDirectory(prefix="crank-bench-") as directory:
            folder = Path(directory)
            build(ir, folder, target="native", native_artifact="exe", optimize=True, build_facts=False,
                  profile=profile, memory_limit=limit)
            result = measure([str(folder / host_target().program_name)], args.repeat)
            result.update(profile=profile, memory_limit=limit)
    except (Fault, ValueError, OSError, subprocess.SubprocessError) as error:
        issue = f"{error.diagnostic.code}: {error.diagnostic.message}" if isinstance(error, Fault) else str(error)
        if args.json:
            print(json.dumps(dict(ok=False, diagnostics=[issue])))
        else:
            print(f"bench: {issue}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(dict(ok=True, **result)))
    else:
        print(f"native release, {args.repeat} runs, minimum {result['min_ns']} ns")
        print("samples (ns)", *result["samples_ns"])
    return 0
