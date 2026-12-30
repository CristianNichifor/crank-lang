#!/usr/bin/env python3
"""The Crank command line (run it as ./crank). The optional WASI filter command requires Wasmtime."""
from contextlib import ExitStack
from pathlib import Path
import argparse
import io
import os
import re
import sys
import time
if __name__ == "__main__" and sys.argv[1:2] == ["build"]:
    # A build is one short process whose objects live until exit, so cyclic
    # collection only re-traverses them; start before the compiler imports.
    import gc
    gc.disable()

ROOT = Path(__file__).resolve().parent

def json_text(value, **options):
    """Plain checks need no JSON encoder."""
    import json
    return json.dumps(value, **options)

def subprocess_errors(name):
    """A subprocess exception class as the tuple of an except clause, which a check need not import the module to name.

    Only a process that loaded subprocess can raise one; in any other, the empty tuple matches nothing."""
    module = sys.modules.get("subprocess")
    return (getattr(module, name),) if hasattr(module, name) else ()

def compile_path(path, **options):
    # Keep the entry point used by documentation tests without importing
    # the module loader for help, formatting or single-source evaluation.
    from crank_lang.frontend.modules import compile_path as compile_file
    return compile_file(path, **options)

def load(path):
    p = Path(path)
    source = p.read_text()
    ast, checker, diagnostics, sources = compile_path(p)
    return source, ast, None, checker, diagnostics

def format_value(value):
    from crank_lang.interpreter.runtime import Result
    if isinstance(value, Result): return f'error: {value.error}' if value.error is not None else str(value.value)
    return str(value)

def memory_limit_argument(text):
    from crank_lang.backends.shared.resource_profile import parse_memory_limit
    try: return parse_memory_limit(text)
    except ValueError as error: raise argparse.ArgumentTypeError(str(error))


def compiler_jobs_argument(text):
    if not (text.isascii() and text.isdigit() and text.strip("0")):
        raise argparse.ArgumentTypeError(f"expected a whole number of at least 1, not {text!r}")
    return int(text)


# Commands that enter only main and the tests; crank build gives the root module's exports a symbol.
PROGRAM_ACTIONS = {"check", "test", "run"}


def evaluate(source, action="run", name="playground.crk", steps=200_000, compiled=None, input_reader=None,
             memory_limit=None, test_filter=None, program_args=(), coverage=False, *, live_stdio=False, owned=False, selection_shadow=None):
    """owned: compiled comes from _compile_path_owned, and the caller reads no tree of it afterwards."""
    from crank_lang.frontend.frontend import compile_source, Fault, error_messages, reject_foreign_features
    start = time.perf_counter()
    if compiled is None: ast, parser, checker, diagnostics = compile_source(source)
    else:
        ast, checker, diagnostics = compiled
        parser = None
    typed = native_evidence = None
    if not diagnostics:
        from crank_lang.ir.ir import _lower_owned_with_native_evidence, lower_with_native_evidence
        checker.program_only = action in PROGRAM_ACTIONS
        checker.include_tests = action in {"check", "test"}
        permissions = getattr(checker, "permissions", None)
        if action == "effects": checker.permissions = None  # the report marks what the table refuses
        try: typed, native_evidence = (_lower_owned_with_native_evidence if owned else lower_with_native_evidence)(checker)
        except Fault as e: diagnostics = [e.diagnostic]
    output = []
    chunks = []
    output_bytes = 0
    pipe_writer = None
    def publish(data, deadline=None, clock=None):
        # A peer can wait for this message before it supplies more input.
        # Keep JSON and embedded evaluations buffered, and never replay a
        # prefix already sent to a live stream.
        if not live_stdio:
            chunks.append(data)
            return
        if pipe_writer is not None:
            return pipe_writer(data, deadline, clock)
        view = memoryview(data)
        while view:
            written = sys.stdout.buffer.write(view)
            if not written: raise OSError("output write failed")
            view = view[written:]
        sys.stdout.buffer.flush()

    def emit(line):
        nonlocal output_bytes
        encoded=(line+"\n").encode("utf-8")
        output_bytes += len(encoded)
        if output_bytes > 65536:
            raise Fault("R001", "Output limit exceeded (64 KiB)", ast.token)
        if not live_stdio: output.append(line)
        publish(encoded)
    def emit_bytes(data, deadline=None, clock=None):
        nonlocal output_bytes
        output_bytes += len(data)
        if output_bytes > 65536: raise Fault("R001","Output limit exceeded (64 KiB)",ast.token)
        if not live_stdio: output.append(data.decode("utf-8", errors="replace"))
        return publish(data, deadline, clock)
    result = {"ok": not diagnostics, "output": output, "diagnostics": [d.render(source, name) for d in diagnostics],
              "issues": [d.issue() for d in diagnostics],
              "warnings": render_warnings(checker, source, name),
              "tokens": len(parser.lossless) if parser else None, "functions": list(checker.functions), "steps": 0}
    if not diagnostics:
        try:
            if action == "effects":
                from crank_lang.semantics.function_effects import compute_function_effects
                from crank_lang.semantics.host_uses import compute_host_uses
                from crank_lang.semantics.task_report import report as report_tasks
                from crank_lang.backends.c.task_file_single import deadline_group
                uses = compute_host_uses(typed)
                report = {
                    "schema": "uni.function_effects",
                    "version": 3,
                    "scope": "Informational may-effects only; this report certifies neither purity nor optimization safety.",
                    "functions": {name: {**summary, "uses": uses[name]}
                                  for name, summary in compute_function_effects(typed).items()},
                    "tasks": report_tasks(typed, explain_file_pairs=True, deadline_group=deadline_group),
                }
                if Path(name).is_file():
                    from crank_lang.frontend.modules import source_libraries
                    from crank_lang.semantics.host_uses import compute_library_uses, display_chain
                    libraries = source_libraries(checker)
                    report["libraries"] = {
                        library: {use: display_chain(typed, libraries, chain) for use, (chain, _) in found.items()}
                        for library, found in compute_library_uses(typed, libraries).items()}
                    if permissions is not None:
                        from crank_lang.frontend.permissions import refusals
                        refused = report["refused"] = {library: {} for library in report["libraries"]}
                        for library, use, fault in refusals(typed, permissions, libraries):
                            refused[library][use] = fault.diagnostic.hint
                output.append(json_text(report, indent=2, sort_keys=True))
            elif action in {"run", "test"}:
                from crank_lang.interpreter.runtime import Interpreter, Result
                vm = Interpreter(typed, emit, steps, input_reader, emit_bytes, native_evidence, memory_limit=memory_limit)
            elif action != "check" or not checker.native_only:
                # Non-executing commands still enforce the interpreter target.
                reject_foreign_features(typed, "interpreter", native_evidence)
            if action == "run":
                if live_stdio:
                    vm.stream_reader = getattr(sys.stdin.buffer, "read1", input_reader)
                    if sys.platform == "linux" and sys.stdin is sys.__stdin__ and input_reader == sys.stdin.buffer.read:
                        from crank_lang.interpreter import os_dirs
                        os_dirs.attach_stdin_pipe(vm, sys.stdin.buffer)
                    if sys.platform == "linux" and sys.stdout is sys.__stdout__:
                        from crank_lang.interpreter import os_dirs
                        if os_dirs.stdout_pipe(getattr(sys.stdout, "buffer", None)):
                            # One unbuffered path preserves order across print,
                            # ordinary writes and deadline-aware writes.
                            pipe_writer = os_dirs.write_pipe_output
                            vm.timed_output = emit_bytes
                vm.program_args = [os.fsencode(argument) for argument in program_args]
                value = vm.run()
                if isinstance(value, Result):
                    if value.error is not None:
                        messages = error_messages(typed.records, typed.functions["main"].attrs["return"])
                        emit(value.error if messages is None else messages[value.error.tag - 1]); result["ok"] = False
                    else: value=value.value
                if isinstance(value,int):
                    result["exit_code"]=value
                    result["ok"]=value==0
            elif action == "test":
                from dataclasses import replace
                from crank_lang.tooling.run_tests import Outcome, cases, failure, failure_line, select, settle, summary
                selected, selection = select(cases(typed.tests, name), test_filter, name)
                if selection: output.append(selection)
                failed = result["failed"] = []
                machine, sites = Interpreter, None
                if coverage:
                    from crank_lang.tooling import coverage as line_coverage
                    machine, sites = line_coverage.CoverageInterpreter, line_coverage.Sites(typed)
                for case in selected:
                    # Independent runtime state, output and step budget for each test.
                    output_bytes = 0
                    printed, written = len(output), len(chunks)
                    vm = machine(typed, emit, steps, input_reader, emit_bytes, native_evidence, memory_limit=memory_limit)
                    vm.sites = sites
                    outcome, rendered = Outcome(), None
                    try:
                        vm.test(typed.tests[case.index])
                        outcome = Outcome(leaked=vm.live, leaked_bytes=vm.heap_bytes)
                    except Fault as e:
                        rendered = e.diagnostic.render(source, name)
                        outcome = Outcome(rendered.split("\n", 1)[0], e.diagnostic.code)
                    except (ValueError, RecursionError, OverflowError) as e:
                        rendered = str(e)
                        outcome = Outcome(rendered)
                    heard = b"".join(chunks[written:]).decode("utf-8", errors="replace")
                    settled = settle(case, replace(outcome, output=heard))
                    if settled.output != heard:
                        # A failed try: its record is the reason, not output.
                        outcome, rendered = settled, settled.ended
                        output[printed:] = settled.output.splitlines()
                        chunks[written:] = [settled.output.encode()]
                    reason = failure(case, outcome)
                    output.append(f"{'PASS' if reason is None else 'FAIL'} {case.name}")
                    if reason is not None:
                        result["diagnostics"].append(rendered or reason)
                        failed.append(failure_line(case, reason, "interpreter"))
                # A file without test blocks must say so instead of reporting 0/0.
                output.append(summary(len(selected) - len(failed), len(selected)) if selected
                              else f"no tests: {name} declares no test blocks")
                result["ok"] = not failed
                if selection_shadow is not None:
                    from crank_lang.tooling.selection_shadow import record
                    record(selection_shadow, typed, name, selected, failed, memory_limit=memory_limit, steps=steps)
                if coverage:
                    # The lines of the selected tests only: --filter narrows what counts as run.
                    result["coverage"] = line_coverage.report(sites, name)
                    output.extend(line_coverage.render(result["coverage"]))
            elif action == "check": output.append("Type and access checks passed.")
            elif action == "ast": output.append(json_text(ast.dump(), indent=2))
            elif action == "ir": output.append(json_text(typed.dump(), indent=2))
            elif action == "effects": pass
            else: raise ValueError(f"Unknown action {action}")
            if action in {"run", "test"}: result["steps"] = vm.steps
        except Fault as e:
            result["ok"] = False
            result["diagnostics"].append(e.diagnostic.render(source, name))
            result["issues"].append(e.diagnostic.issue())
        except (ValueError, RecursionError, OverflowError) as e:
            result["ok"] = False
            result["diagnostics"].append(str(e))
    result["action"]=action
    raw=b"".join(chunks)
    result["stdout"]=raw.decode("utf-8",errors="replace")
    if raw:
        import base64
        result["stdout_base64"] = base64.b64encode(raw).decode()
    else:
        result["stdout_base64"] = ""
    result["milliseconds"] = round((time.perf_counter() - start) * 1000, 3)
    return result

def render_warnings(checker, source, name):
    return list(dict.fromkeys(d.render(source, name) for d in getattr(checker, "warnings", ())))

def unsafe_policy(args, checker, diagnostics):
    if getattr(args, "strict_unsafe", False):
        from crank_lang.frontend.unsafe_advice import enforce
        return enforce(checker, diagnostics)
    return diagnostics


def report_warnings(checker, source, name):
    for line in render_warnings(checker, source, name): print(line, file=sys.stderr)

def item_doc_message(fault):
    from crank_lang.tooling.item_docs import diagnostic_text
    return diagnostic_text(fault)


def project_item_doc_diagnostics(entry, sources, *, target=None, platform=None):
    """Check user modules selected by this compilation, without running examples."""
    from crank_lang.frontend.modules import ParseCache
    from crank_lang.frontend.target_files import file_target
    from crank_lang.tooling.item_docs import check

    parse_cache = ParseCache()
    entry = Path(entry).resolve()
    target = target or file_target(entry)
    bundled = (ROOT / "base", ROOT / "core")
    paths = {entry}
    for path in map(Path, sources):
        if path.suffix != ".crk": continue
        path = path.resolve()
        if not any(path.is_relative_to(collection) for collection in bundled):
            paths.add(path)
    return [fault for path in sorted(paths)
            for fault in check(path, target=target, platform=platform, collect_examples=False, parse_cache=parse_cache)[1]]


def attach_item_doc_diagnostics(result, faults):
    details = list({item_doc_message(fault): fault for fault in faults}.values())
    result["item_diagnostics"] = details
    if details:
        result["ok"] = False
        result["output"] = []
        result["diagnostics"].extend(map(item_doc_message, details))


def doc_view(args, *, platform=None):
    """Show checked items and example identities without executing anything."""
    from crank_lang.tooling.item_docs import check

    items, diagnostics, attached = check(args.file, target=args.target, platform=platform)
    examples = [{"file": example.file, "line": example.line, "actions": list(example.actions), **details}
                for example, details in attached]
    if args.json:
        print(json_text({"ok": not diagnostics, "items": items, "diagnostics": diagnostics, "examples": examples}))
    else:
        for fault in diagnostics: print(item_doc_message(fault), file=sys.stderr)
        print(f"{len(items)} item doc blocks checked, {len(diagnostics)} errors, {len(examples)} examples")
    return 1 if diagnostics else 0


def bundled_module_arguments(args):
    """Replace core:name and base:name in the FILE of crank api and crank doc by the bundled file.

    Returns None to continue, or the exit status after reporting a name that does not
    resolve. Reads only the bundled library, as an import of the same name does."""
    from crank_lang.frontend.frontend import Fault
    from crank_lang.tooling.bundled_names import bundled_file, fault_issue, fault_text, is_bundled_name
    args.file_label = args.file
    if is_bundled_name(getattr(args, "check", None)):
        raise ValueError(f"--check reads a saved copy from a file, and {args.check} is a module name. Write ./{args.check} for a file of that name.")
    try:
        for option in ("file", "compare"):
            spelling = getattr(args, option, None)
            if is_bundled_name(spelling):
                setattr(args, option, str(bundled_file(spelling, args.target)))
    except Fault as fault:
        if args.command == "doc" and args.json:
            print(json_text({"ok": False, "items": [], "diagnostics": [fault_issue(fault)], "examples": []}))
        else:
            print(fault_text(fault), file=sys.stderr)
        return 1
    return None


def check_from_cache(args, source, stored=None):
    """The result of crank check --cache, or None when the ordinary check must answer.

    stored gives (Checked or None, the store) for a file; without it the files in .crank-cache do.
    A Refused among them is reported as the ordinary check does."""
    if stored is None: from crank_lang.incremental.module_cache import check_cached as stored
    found, store = stored(args.file)
    if found is None: return None
    if found.diagnostics:
        if not found.loaded: raise found.fault()
        from types import SimpleNamespace
        return evaluate(source, "check", args.file, args.steps, (None, SimpleNamespace(functions=()), found.diagnostics))
    if args.cache == "verify":
        from crank_lang.incremental.module_cache import differences
        wrong = [f"{path}: {name} ({group})" for path, name, group in differences(store)]
        if wrong: raise ValueError("the check cache differs from a new check; please report this:\n" + "\n".join(wrong))
    result = {"ok": True, "output": ["Type and access checks passed."], "diagnostics": [], "issues": [],
              "warnings": render_warnings(found, source, args.file), "tokens": None, "functions": None, "steps": 0,
              "action": "check", "stdout": "", "stdout_base64": "", "milliseconds": 0.0}  # run_command sets the time
    if args.check_items and args.cache == "on":
        attach_item_doc_diagnostics(result, project_item_doc_diagnostics(args.file, store.modules))
    return result

def print_json(args, result):
    """Print the one object of --json.

    The names in functions are numbered across the whole program, so a check of the edited modules cannot
    give them. Under --cache on they are null for every answer: the shape must not depend on what was cached."""
    if args.command == "check" and args.cache == "on": result["functions"] = None
    print(json_text(result))

def show_failures(failed):
    if failed: print(f"{len(failed)} failed:", *failed, sep="\n")

def display(result, failures=True):
    if result.get("action")=="run":
        if encoded := result.get("stdout_base64"):
            import base64
            sys.stdout.buffer.write(base64.b64decode(encoded))
        sys.stdout.buffer.flush()
    else:
        for line in result["output"]: print(line)
    for line in result.get("warnings", ()): print(line, file=sys.stderr)
    for line in result["diagnostics"]: print(line, file=sys.stderr)
    tokens=f"; {result['tokens']} tokens" if result['tokens'] is not None else ""
    print(f"[{result['milliseconds']:.2f} ms{tokens}; {result['steps']} interpreter steps]", file=sys.stderr)
    if failures: show_failures(result.get("failed", ()))
    return result.get("exit_code",0 if result["ok"] else 1)

def reports_one_json_object(args):
    """Whether this check, run or test prints one JSON object, so a failure before evaluation must too.

    A compiled run or test passes the program's own output through, and prints no object on success either."""
    if not getattr(args, "json", False) or args.command not in PROGRAM_ACTIONS: return False
    if args.command == "test" and args.docs: return True
    backend = getattr(args, "backend", "interpreter")
    return backend == "interpreter" or args.command == "test" and (backend == "all" or args.native_coverage)

def early_failure(args, messages, issues=(), warnings=(), started=None):
    """The --json object of a check, run or test that failed before evaluation.

    It has the keys evaluate gives a program with a semantic error, so a client reads a stale
    lock, a missing project, a parse error and a type error the same way. issues has an entry
    for each coded diagnostic; a host error such as a missing file has only its text."""
    result = {"ok": False, "output": [], "diagnostics": list(messages), "issues": list(issues),
              "warnings": list(warnings)}
    if args.command == "test" and args.docs:
        return {**result, "passed": 0, "total": 0, "examples": []}
    if args.command == "test" and args.native_coverage: result["failed"] = []
    elapsed = 0.0 if started is None else round((time.perf_counter() - started) * 1000, 3)
    return {**result, "tokens": None, "functions": [], "steps": 0, "action": args.command,
            "stdout": "", "stdout_base64": "", "milliseconds": elapsed}

# What an example reads from standard input in crank demo and crank play; any other finds it empty.
EXAMPLE_INPUT = {
    "config-arena-report": "config/sample.cfg",
    **dict.fromkeys(("direct-capabilities", "identifier-intern", "record-buffer", "utf8-echo", "word-count"), "cli/sample.txt"),
}

def evaluate_example(path, action):
    given = EXAMPLE_INPUT.get(path.stem)
    data = io.BytesIO((ROOT / "examples" / given).read_bytes() if given else b"")
    return evaluate(path.read_text(), action, str(path), input_reader=data.read)

def check_target_imports(checker, diagnostics, target):
    """Report the same import failures as a build for this target."""
    if diagnostics or target != "wasm" or not checker.target_restricted_imports:
        return diagnostics
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.target_files import require_target_modules
    try:
        require_target_modules(checker, target)
    except Fault as fault:
        return [fault.diagnostic]
    return diagnostics


def check_other_targets(args, source, checker, result, doc_sources, budget_views):
    """Check a program again for each other target that its modules have files for.

    No code goes unchecked because the target of the machine does not use it."""
    from crank_lang.frontend.target_files import TARGETS, file_target
    if file_target(args.file): return result
    for target in TARGETS:
        if target == checker.target_files[0]: continue
        ast, other, diagnostics, sources = compile_path(args.file, target=target)
        diagnostics = unsafe_policy(args, other, check_target_imports(other, diagnostics, target))
        found = evaluate(source, "check", args.file, args.steps, (ast, other, diagnostics))
        if not found["ok"]:
            found["output"].append(f"The program fails for target {target}.")
            return found
        if args.check_items: doc_sources.append((sources, target))
        if args.budgets: budget_views.append((target, other, sources))
    result["output"].append(f"Checked for targets {' and '.join(TARGETS)}: {', '.join(checker.target_files[1])} has a file for each.")
    return result

def demo():
    """One-command smoke demonstration, including native/Wasm when installed."""
    failures = 0
    for p in sorted((ROOT / "examples").glob("*.crk")):
        for action in ("run", "test") if re.search(r'^test "', p.read_text(), re.M) else ("run",):
            print(f"\n--- {p.name}: {action} ---", flush=True)
            if display(evaluate_example(p, action)):
                failures += 1; print(f"FAIL {p.name}: {action}")
    print("\n--- Expected compile-time rejections ---", flush=True)
    for p in sorted((ROOT / "examples" / "invalid").glob("*.crk")):
        result = evaluate(p.read_text(), "check", str(p))
        expected = p.read_text().splitlines()[0].removeprefix("// expect: ").strip()
        found = any(f"[{expected}]" in d for d in result["diagnostics"])
        print(f"{'PASS' if found else 'FAIL'} {p.name}: expected {expected}")
        if not found: failures += 1; display(result)
    print("\n--- Native and WebAssembly numeric exports ---", flush=True)
    import subprocess
    from crank_lang.backends.c.backend import build
    from crank_lang.tooling.run_folders import build_folder
    try:
        _, _, _, checker, ds = load(ROOT / "examples" / "numeric.crk")
        with build_folder(ROOT / "examples" / "numeric.crk") as folder:
            artifacts, manifest = build(checker, folder)
            for p in artifacts: print(p.relative_to(ROOT))
            for name, args, expected in [("sum_to", ["100"], "5050"), ("square", ["12"], "144"), ("clamp", ["20", "0", "10"], "10")]:
                native = subprocess.run([sys.executable, str(ROOT / "crank"), "call", str(folder), name, *args], capture_output=True, text=True, timeout=5)
                wasm = subprocess.run(["node", str(ROOT / "runtime/js/wasm-call.mjs"), str(folder), name, *args], capture_output=True, text=True, timeout=5)
                valid = native.returncode == wasm.returncode == 0 and float(native.stdout) == float(wasm.stdout) == float(expected)
                print(f"{'PASS' if valid else 'FAIL'} {name}: native={native.stdout.strip()}, wasm={wasm.stdout.strip()}")
                if not valid: failures += 1
    except (OSError, ValueError, *subprocess_errors("SubprocessError")) as e:
        failures += 1; print(f"Backend demo failed: {e}", file=sys.stderr)
    print(f"\n{'All demonstrations passed.' if not failures else f'{failures} demonstration(s) failed.'}")
    return 1 if failures else 0

def play():
    files = sorted((ROOT / "examples").glob("*.crk"))
    selected = 0
    state = {"output": ["Choose an action below."], "diagnostics": [], "ok": True}
    while True:
        if sys.stdout.isatty(): print("\033[2J\033[H", end="")
        print("Crank examples\n")
        print(f"Program: {files[selected].name}\nStatus: {'OK' if state['ok'] else 'REJECTED'}\n")
        for line in (state["output"] + state["diagnostics"])[-20:]: print(line)
        print("\n[r] run  [t] tests  [c] check  [s] source  [n] next example  [q] quit")
        try: command = input("> ").strip().lower()
        except (EOFError, KeyboardInterrupt): print(); return 0
        if command == "q": return 0
        if command == "n": selected = (selected + 1) % len(files); state = {"output": ["Example selected."], "diagnostics": [], "ok": True}
        elif command == "s": state = {"output": files[selected].read_text().splitlines(), "diagnostics": [], "ok": True}
        elif command in {"r", "t", "c"}: state = evaluate_example(files[selected], {"r": "run", "t": "test", "c": "check"}[command])

def profile(args):
    if args.alloc + args.compiler + args.functions != 1:
        raise ValueError("profile needs exactly one of --alloc, --functions or --compiler")
    from crank_lang.tooling.run_folders import run_folder
    reports = []
    if args.functions:
        from crank_lang.tooling import function_profile
        data = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""
        with run_folder(args.file, "functions") as folder:
            reports.append(function_profile.profile_native(args.file, folder, data))
        render = function_profile.render
    elif args.alloc:
        from crank_lang.tooling import alloc_profile
        data = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""
        if args.backend in {"interpreter", "both"}:
            reports.append(alloc_profile.profile_interpreter(args.file, args.steps, lambda *size: data)[0])
        if args.backend in {"native", "both"}:
            with run_folder(args.file, "alloc") as folder:
                reports.append(alloc_profile.profile_native(args.file, folder, data))
        render = alloc_profile.render
    else:
        from crank_lang.tooling import compiler_phase_report
        reports.append(compiler_phase_report.profile_compiler(args.file, memory=args.memory))
        render = compiler_phase_report.render
    if args.json: print(json_text(reports[0] if len(reports) == 1 else reports, indent=2))
    else: print("\n\n".join(render(report) for report in reports))
    return 0

class DeferredColorHelpFormatter(argparse.HelpFormatter):
    """Resolve the help colour theme and the terminal width only when help or an error is rendered.

    argparse creates a formatter for every add_argument call; resolving the
    theme there imports _colorize on every invocation, including builds, and
    asking for the width of the terminal imports shutil.
    """
    def __init__(self, prog, indent_increment=2, max_help_position=24, width=None, **options):
        super().__init__(prog, indent_increment, max_help_position, 80 if width is None else width, **options)
        if width is None:
            # The two attributes that argparse derives from the width; __getattr__ supplies them.
            del self._width, self._max_help_position
            self._requested_help_position = max_help_position

    def _set_color(self, color):
        self._requested_color = color

    def __getattr__(self, name):
        if name in ("_theme", "_decolor") and "_requested_color" in self.__dict__:
            super()._set_color(self.__dict__.pop("_requested_color"))
            return getattr(self, name)
        if name in ("_width", "_max_help_position") and "_requested_help_position" in self.__dict__:
            import shutil
            self._width = shutil.get_terminal_size().columns - 2
            self._max_help_position = min(self.__dict__.pop("_requested_help_position"),
                                          max(self._width - 20, self._indent_increment * 2))
            return getattr(self, name)
        raise AttributeError(name)


def collection_arguments(parser):
    parser.add_argument("--collection", action="append", default=[], metavar="NAME=DIR",
                        help="Name a collection root for import \"NAME:path\"; overrides crank.toml")
    parser.add_argument("--unlocked", action="store_true",
                        help="Skip the crank.lock check of named roots for this one command (E802)")

def main(words=None, stored=None):
    """Run the command in words, or in sys.argv. stored is for a round of --watch: see check_from_cache and build_watch.Rounds."""
    try:
        with ExitStack() as folders: return run_command(folders, words, stored)
    except RecursionError:
        return main_on_deep_stack(words, stored)

def main_on_deep_stack(words=None, stored=None):
    """Run the command again from the start on a thread whose stack fits deep nesting.

    The frontend reports nesting past its own limit as E003. A pass after it may need several
    Python frames for each level of an expression that the frontend accepted, such as a sum of
    some hundred terms, and so run out on the main thread. A second failure is reported, not raised."""
    import threading
    from crank_lang.interpreter.runtime import DEEP_PYTHON_FRAMES, DEEP_STACK_BYTES
    outcome = []
    def body():
        try:
            with ExitStack() as folders: outcome.append((run_command(folders, words, stored), None))
        except RecursionError:
            print("error[E003]: Type or expression nesting exceeds the prototype limit", file=sys.stderr)
            outcome.append((1, None))
        except BaseException as error: outcome.append((None, error))
    frames, stack = sys.getrecursionlimit(), threading.stack_size()
    sys.setrecursionlimit(max(frames, DEEP_PYTHON_FRAMES))
    try:
        threading.stack_size(DEEP_STACK_BYTES)
        worker = threading.Thread(target=body, name="crank-deep-nesting", daemon=True)
        try: worker.start()
        finally: threading.stack_size(stack)
        worker.join()
    finally:
        sys.setrecursionlimit(frames)
    code, error = outcome[0]
    if error is not None: raise error
    return code

def also_doc_examples(args, status):
    """The status of crank test FILE with the examples in the /// comments of FILE run as well."""
    if args.command != "test" or args.filter is not None or not str(args.file).endswith(".crk"): return status
    from crank_lang.tooling.doc_tests import run as run_doc_tests
    return max(status, run_doc_tests([args.file], evaluate, compile_path, print, args.steps, backend=args.backend,
                                     silent_when_none=True, timeout_ms=args.compiled_timeout_ms))


class UnusedParser:
    """Takes the options of a command that this invocation did not name, and keeps none of them."""
    def add_argument(self, *names, **options): return None
    def add_mutually_exclusive_group(self, **options): return self
    def add_subparsers(self, **options): return self
    def add_parser(self, name, **options): return self


class CommandParsers:
    """The subcommands of crank: every one, or only the one that the command line names.

    Building all the parsers costs more than a small check, and argparse reads only the one it
    dispatches to. The list of commands in crank --help and in the error for an unknown command
    needs them all, so command_parser builds them all there."""
    def __init__(self, action, only):
        self.action, self.only, self.names = action, only, []

    def add_parser(self, name, **options):
        self.names.append(name)
        if self.only is None or name == self.only: return self.action.add_parser(name, **options)
        return UnusedParser()


def command_parser(only=None):
    """The crank parser, its run-wasi-filter and fuzz parsers and the commands that have a project entry.

    With only, the parser has that one command; a word that names no command gives the full parser,
    which reports it."""
    p = argparse.ArgumentParser(prog="crank", usage="crank COMMAND [OPTIONS] (crank --help lists the commands)",
                                description=__doc__, formatter_class=DeferredColorHelpFormatter)
    # An explicit prog skips formatting the parent usage (it has no positionals).
    sub = CommandParsers(p.add_subparsers(dest="command", required=True, prog=p.prog, metavar="COMMAND"), only)

    def grouped_help():
        # Fixed-width plain text: the same bytes in any terminal.
        from crank_lang.tooling.cli_help import render
        return render({action.dest: action.help for action in sub.action._choices_actions}, __doc__)
    p.format_help = grouped_help
    strict_help = "Reject unverified raw offsets and potentially overlapping raw slice loans"
    project_commands = {"check", "run", "test", "build", "doc", "snapshot"}
    entry_help = "Source file (default project entry or main.crk beside the nearest crank.toml)"
    s = sub.add_parser("snapshot", help="Compare program stdout with a named snapshot", allow_abbrev=False,
                       formatter_class=DeferredColorHelpFormatter)
    s.add_argument("name", help="Snapshot name under snapshots/ beside the source")
    s.add_argument("file", nargs="?", help=entry_help + ". Pass program arguments after --")
    s.add_argument("--update", action="store_true", help="Record successful stdout instead of comparing it")
    s.add_argument("--backend", choices=["interpreter", "native", "wasm", "direct-wasm"], default="interpreter")
    s.add_argument("--memory-limit", type=memory_limit_argument, metavar="BYTES")
    for command, summary in (("run", "Run main on the interpreter or a chosen backend"),
                             ("check", "Check a program and its tests without running them"),
                             ("test", "Run test blocks; --backend all compares the four backends"),
                             ("ast", "Print the parsed syntax tree as JSON"),
                             ("tokens", "Print the tokens of a source file"),
                             ("ir", "Print the typed intermediate representation as JSON"),
                             ("effects", "Report the may-effects and host uses of each function as JSON")):
        s = sub.add_parser(command, help=summary, formatter_class=DeferredColorHelpFormatter)
        if command in project_commands:
            suffix = ". Pass program arguments after --" if command == "run" else ""
            s.add_argument("file", nargs="?", help=entry_help + suffix)
        else:
            s.add_argument("file", help="A source file")
        s.add_argument("--json", action="store_true", help="Emit machine-readable diagnostics and results")
        if command in {"check", "run", "test"}:
            s.add_argument("--strict-unsafe", action="store_true", help=strict_help)
        s.add_argument("--steps", type=int, default=200_000,
                       help="Interpreter steps per test (default 200000), independent of compiled timeouts"
                       if command == "test" else None)
        s.add_argument("--explain-generics", action="store_true",
                       help="Print each call whose comptime arguments were inferred, in its explicit form")
        collection_arguments(s)
        if command in {"check", "ast", "ir", "effects"}:
            s.add_argument("--target", choices=["native", "wasm", "windows-msvc"],
                           help="The target whose files are read of a module that has one per target; windows-msvc is native, "
                                "and refuses the modules that its runtime does not have (E208)"
                                + ("; without it, the program is checked for each" if command == "check" else " (default: native)"))
        if command in {"run","test"}:
            s.add_argument("--memory-limit", type=memory_limit_argument, metavar="BYTES",
                           help="Bound live heap bytes, e.g. 64MiB; an allocation past it fails with OutOfMemory")
            s.add_argument("--backend",choices=["interpreter","native","wasm","direct-wasm","all"] if command=="test" else ["interpreter","native","wasm","direct-wasm"],default="interpreter")
        if command=="check":
            s.add_argument("--budgets", action="store_true",
                           help="Measure the project against [budgets] in crank.toml after a fresh check")
            s.add_argument("--check-items", action="store_true",
                           help="Validate item documentation in the checked source modules without running examples")
            s.add_argument("--cache", choices=["off", "on", "verify"], default="off",
                           help="Check only the modules that an edit can reach, from results in .crank-cache beside the file; "
                                "verify also runs the ordinary check and compares. With --json, on gives null for functions")
            s.add_argument("--watch", action="store_true",
                           help="Stay and check again whenever a file that the check read changes, until Ctrl-C. "
                                "With --json, one object per line, with round and changed and null for functions")
        if command=="test":
            s.add_argument("--compiled-timeout-ms", type=int, metavar="MS",
                           help="Wait 1 to 2147483647 ms for each native or Wasm test result, including host startup "
                                "(default 15000 ms, excludes compilation and doc example main functions)")
            s.add_argument("--selection-shadow", type=Path, metavar="REPORT",
                           help="Record predicted affected tests in JSON while running every interpreter test")
            s.add_argument("--filter", metavar="TEXT", help="Run only the tests whose name contains TEXT; with --docs, the examples whose FILE:LINE does")
            s.add_argument("--native-coverage", action="store_true",
                           help="Instrument emitted native statement lines in user modules (--backend native)")
            s.add_argument("--coverage", action="store_true",
                           help="Report which statement lines of your modules the tests ran on the interpreter (--backend interpreter or all)")
            s.add_argument("--docs", action="store_true",
                           help="Run the `crk test` examples of FILE instead: a .md document, the /// comments of a "
                                ".crk file, or every such file in a folder")
            s.add_argument("--check-items", action="store_true",
                           help="With --docs, also validate /// attachments, symbol links and constants in selected .crk files")
            s.add_argument("--foreign-object", action="append", default=[], metavar="PATH",
                           help="Link a trusted native ELF or Mach-O .o or regular .a archive (repeatable, ordered, --backend native only)")
            s.add_argument("--link-library", action="append", default=[], metavar="NAME",
                           help="Link a system library, as -lNAME does; c is libc (repeatable, ordered, --backend native only)")
    s = sub.add_parser("run-wasi-filter", help="Build and run a byte filter on explicitly granted WASI 0.2 streams",
                       description="Compile transform(u8) -> u8 on inherited streams or preopened files. Requires the Wasmtime "
                                   "Python bindings. Progress goes to stderr. See docs/guides/wasi-held-streams.md.",
                       allow_abbrev=False, formatter_class=DeferredColorHelpFormatter)
    s.add_argument("file", help="Crank library exporting transform with the C ABI")
    filter_parser = s
    streams = s.add_mutually_exclusive_group(required=True)
    streams.add_argument("--allow-stdin", action="store_true", help="Grant input from inherited stdin")
    streams.add_argument("--preopen-files", nargs=4, metavar=("IN_DIR", "INPUT", "OUT_DIR", "OUTPUT"),
                         help="Grant the host two trusted directories for one regular input and one new output. "
                              "Use single filenames. Excludes --allow-stdin and --allow-stdout.")
    s.add_argument("--allow-stdout", action="store_true", help="Grant output to inherited stdout")
    s.add_argument("--cancel-stdin", action="store_true",
                   help="With --preopen-files, cancel when inherited stdin becomes readable or closes")
    s.add_argument("--wasm-backend", choices=["direct", "clang"], default="direct")
    s.add_argument("--limit", type=int, required=True, help="Maximum bytes in a frame (1 to 4096)")
    s.add_argument("--frames", type=int, default=1, help="Maximum frames to transfer (default 1)")
    s.add_argument("--read-some", action="store_true", help="Flush after each nonempty read")
    s.add_argument("--timeout-ms", type=int, default=5000, help="Polling deadline for all frames (1 to 60000 ms, default 5000)")
    s = sub.add_parser("run-wasm-workers", help="Run a trusted program on Wasm workers (experimental)",
                       description="Run once with Clang or Direct Wasm and up to eight Node workers. Requires task.parallel(host), groups of "
                                   "at least two adjacent spawns and no allocation or nested groups. Clang also excludes recursion. "
                                   "Print JSON with the signed result, submission count and thread ID. See docs/reference/wasm-workers.md.",
                       formatter_class=DeferredColorHelpFormatter)
    s.add_argument("file", help="Trusted local Crank program with main(host: Host) -> i32")
    s.add_argument("--wasm-backend", choices=["clang", "direct"], default="clang",
                   help="Compile worker groups through Clang (default) or directly to Wasm (experimental)")
    s.add_argument("--workers", type=int, choices=range(1, 9), default=1,
                   help="Maximum Node workers besides the caller (default 1). Each group keeps at least one task on the caller")
    s.add_argument("--timeout-ms", type=int, default=30000,
                   help="Stop the Node invocation after 1 to 30000 milliseconds (default 30000, excludes compilation)")
    s.add_argument("--read-file", action="append", default=[], metavar="PATH",
                   help="Grant read access to a stable regular file by its exact path (repeatable)")
    s.add_argument("--read-dir", action="append", default=[], metavar="PATH",
                   help="Grant read access to a directory by its exact path (repeatable)")
    s.add_argument("--write-dir", action="append", default=[], metavar="PATH",
                   help="Grant write access to a directory by its exact path (repeatable)")
    s.add_argument("--stdin", "--allow-stdin", action="store_true", help="Grant input from inherited stdin")
    s.add_argument("--stdout", "--allow-stdout", action="store_true", help="Grant output to inherited stdout")
    s.add_argument("--stderr", "--allow-stderr", action="store_true", help="Grant output to inherited stderr")
    collection_arguments(s)
    s = sub.add_parser("build", help="Compile a complete program and scalar exports through C/Clang", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("file", nargs="?", help=entry_help)
    s.add_argument("-o", "--output", help="Folder for the result; without it, a folder for this source file in outputs/build")
    s.add_argument("--cache", choices=["off", "on", "verify"], default="off",
                   help="Linux: on stops when the output is what the same command, sources, compiler and tools "
                        "made last time; off builds; verify builds and compares (default: %(default)s)")
    s.add_argument("--check-items", action="store_true",
                   help="Validate item documentation in the built source modules without running examples")
    s.add_argument("--watch", action="store_true",
                   help="Stay and build the native program again whenever a file that it was made from changes, until Ctrl-C. "
                        "The last program stays in place until the next one is complete")
    s.add_argument("--watch-compiler", choices=["fresh", "incremental"],
                   help="With --watch, choose the fresh compiler (default) or reuse checked modules experimentally. "
                        "On Linux, incremental also supports --native-artifact shared for hosted libraries")
    s.add_argument("--target", choices=["both", "native", "wasm", "windows-msvc"],
                   help="Default: both, and native with --watch; "
                        "windows-msvc is for --emit c alone: the C is checked for the runtime that MSVC compiles")
    collection_arguments(s)
    s.add_argument("--profile", choices=["hosted", "bounded", "freestanding"],
                   help="Bounded is hosted under a required --memory-limit; freestanding requires "
                        "--target wasm or native and prohibits host I/O and allocation")
    s.add_argument("--no-trap", action="store_true",
                   help="Reject every operation that could trap unless proven safe (E720)")
    s.add_argument("--memory-limit", type=memory_limit_argument, metavar="BYTES",
                   help="Bound live heap bytes, e.g. 64MiB; an allocation past it fails with OutOfMemory")
    s.add_argument("--wasm-memory-pages", type=int, metavar="N",
                   help="Deprecated, use --memory-limit. Fix initial and maximum Wasm memory to N pages (2–65536), requires --target wasm")
    s.add_argument("--native-artifact", choices=["exe", "shared", "both", "static"],
                   help="Select native link products (default: shared library plus executable when main exists); "
                        "static writes libmodule.a and module.d, and requires a program without main")
    s.add_argument("--emit", choices=["c"],
                   help="Write only module.c, module.h and the make dependency file module.d, for another build "
                        "system to compile; runs no C compiler")
    s.add_argument("--library-name", metavar="NAME",
                   help="Start the C names of exported error enums with NAME (default: the name of the source file); "
                        "two libraries in one program need different names")
    s.add_argument("--foreign-object", action="append", default=[], metavar="PATH",
                   help="Link a trusted native ELF or Mach-O .o or regular .a archive (repeatable, ordered, native only)")
    s.add_argument("--link-library", action="append", default=[], metavar="NAME",
                   help="Link a system library, as -lNAME does; c is libc (repeatable, ordered, native only)")
    s.add_argument("--foreign-header", action="append", default=[], metavar="PATH",
                   help="Check the generated C declarations against this C header (repeatable, native only)")
    s.add_argument("--foreign-bitcode", action="append", default=[], metavar="PATH",
                   help="Link a trusted LLVM bitcode .bc built by the same Clang (repeatable; needs --native-lto)")
    s.add_argument("--release", action="store_true", help="Optimize: Clang -O3 native, -O2 Wasm, instead of -O0")
    s.add_argument("--strict-unsafe", action="store_true", help=strict_help)
    s.add_argument("--verify-ir", action="store_true",
                   help="check compiler invariants at concrete transformation boundaries")
    s.add_argument("--build-facts", action="store_true",
                   help="Write build.json, the facts of the build, also without --release (which writes it)")
    s.add_argument("--reproduce-check", action="store_true",
                   help="Write build.json and repeat the build in a fresh folder. Report E817 if facts or artifacts differ")
    s.add_argument("--threads", type=int, metavar="N", default=0,
                   help="Native only: the threads of task.parallel(host), the caller's included; without it every task runs on the caller")
    # An experiment without a promise: the compiler's own processes, this one included. The output is the same.
    s.add_argument("--compiler-jobs", type=compiler_jobs_argument, default=1, metavar="N", help=argparse.SUPPRESS)
    # These shortened --component before the option above made them ambiguous.
    s.add_argument("--com", "--comp", dest="component", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--borrowed-dispatch", action="append", metavar="TRAIT=RECORD[,RECORD...]",
                   help="Use indirect borrowed trait calls for the selected plain records (repeat for another trait)")
    s.add_argument("--file-read-deadlines", action="store_true",
                   help="Apply time.cancel_after to one read or, with --parallel-file-reads, a group of 2 to 8 on hosted native Linux, macOS or Windows. Requires exclusive read access")
    s.add_argument("--parallel-io", action="store_true",
                   help="Allow 2 to 32 adjacent direct fs.read, fs.read_at, fs.sync or fs.write spawns "
                        "(writes take a literal or named []u8 slice) "
                        "in a parallel join_all scope with implicit joins on hosted native Linux, macOS or Windows. "
                        "Windows requires exclusively held synchronous local binary files. "
                        "Use --threads N (N >= 2). Requires stable regular files for reads, exclusive "
                        "files for writes and syncs, independent storage budgets and unobservable inter-file order")
    s.add_argument("--parallel-file-writes", action="store_true",
                   help="Allow 2 to 8 independent literal fs.write spawns on hosted native Linux, macOS or Windows "
                        "with --threads N (N >= 2). Requires exclusive files, independent storage budgets "
                        "and unobservable inter-file order")
    s.add_argument("--parallel-file-reads", action="store_true",
                   help="Allow 2 to 8 independent regular-file reads on hosted native Linux, macOS or Windows "
                        "with --threads N (N >= 2). Windows requires exclusively held "
                        "synchronous local binary files. Requires stable files and permits access-time reordering")
    simd = s.add_mutually_exclusive_group()
    simd.add_argument("--native-simd", action=argparse.BooleanOptionalAction, default=None,
                      help="Control Clang SIMD lowering (on by default for hosted native x86-64 and AArch64 builds)")
    simd.add_argument("--scalar", action="store_true",
                      help="Use portable scalar lowering for hosted native and Direct Wasm builds")
    s.add_argument("--target-cpu", metavar="NAME",
                   help="Native release only: tune for a CPU (Clang -march/-mcpu, e.g. native, x86-64-v3); default portable")
    s.add_argument("--native-lto", choices=["auto", "none", "thin", "full"], default="auto",
                   help="Native link-time optimization through LLD (default: auto, which is thin for "
                        "--release when ld.lld is on PATH and none otherwise); none compiles a release "
                        "build as one C unit; thin keeps per-module reuse through a persistent ThinLTO "
                        "backend cache")
    s.add_argument("--reuse-direct", action="store_true",
                   help="Reuse a matching hosted Direct Wasm release in a trusted, exclusive -o folder")
    s.add_argument("--wasm-fuse-try-push", action=argparse.BooleanOptionalAction, default=None,
                   help="Immediate try-push fusion; direct Wasm only, default on")
    s.add_argument("--wasi", action="store_true",
                   help="Wasm: emit a WASI preview 1 command module (wasi_snapshot_preview1, _start)")
    network = s.add_mutually_exclusive_group()
    network.add_argument("--wasi-requests", dest="wasi_socket", action="store_const", const="requests", default=False,
                         help="With --wasi, request one TCP dial or accept on descriptor 4")
    network.add_argument("--wasi-batch", dest="wasi_socket", action="store_const", const="batch", default=False,
                         help="With --wasi, request an ordered TCP batch on descriptor 5")
    network.add_argument("--wasi-grants", dest="wasi_socket", action="store_const", const="grants", default=False,
                         help="With --wasi, claim independent TCP streams on descriptors 6 through 13")
    network.add_argument("--wasi-socket", action="store_true",
                   help="With --wasi, let core:net claim a preconnected stream on descriptor 3")
    s.add_argument("--component", action="store_true",
                   help="Wasm: exports follow the component model's canonical ABI; also writes module.wit and module.component.wasm; E217 for what WIT cannot state")
    s.add_argument("--wasm-backend", choices=["clang", "direct"], default="clang",
                   help="Experimental direct emitter requires --target wasm; --release leaves out trap reports")
    s.add_argument("--dwarf", action="store_true",
                   help="Direct Wasm hosted debug builds: include DWARF 4 source locations and eligible locals, implies --line-table")
    s.add_argument("--line-table", action="store_true",
                   help="Direct Wasm debug builds: add the crank.lines line table, so a trap without a check names its line")
    s = sub.add_parser("call", help="Call a compiled native export; run this in a separate process", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("directory"); s.add_argument("name"); s.add_argument("args", nargs="*")
    s = sub.add_parser("doc", help="Inspect checked item documentation without running examples",
                       formatter_class=DeferredColorHelpFormatter)
    s.add_argument("file", nargs="?", help=entry_help + ", or a bundled module name such as core:fs or base:mem")
    s.add_argument("--json", action="store_true", help="Report items, diagnostics and example identities as JSON")
    s.add_argument("--target", choices=["native", "wasm", "windows-msvc"],
                   help="Select target-specific module files")

    s = sub.add_parser("verify", help="Run interpreter/native/Wasm conformance and rejection tests", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("--phase", choices=["all", "units", "corpus", "docs"], default="all",
                   help="Select the complete gate (default), unit tests, the fixture corpus, or checked documentation")
    s.add_argument("--checked-docs", action="append", default=[], metavar="PATH",
                   help="Verify checked item documentation and examples under PATH (repeatable)")
    s.add_argument("--shard-index", type=int)
    s.add_argument("--shard-count", type=int)
    s.add_argument("--output-dir", help="Evidence directory (default: outputs/conformance for the full gate, "
                   "otherwise a per-phase/shard subdirectory)")
    s.add_argument("--parallel", action="store_true",
                   help="Run every units and corpus shard concurrently and validate their union")
    s.add_argument("--jobs", type=int, help="Concurrent shard processes for --parallel (default: all)")
    fuzz_parser = sub.add_parser("fuzz", help="Compare all four backends on generated programs or application inputs",
                                 formatter_class=DeferredColorHelpFormatter)
    fuzz_mode = fuzz_parser.add_mutually_exclusive_group()
    fuzz_mode.add_argument("--seed", type=int, help="First seed (unsigned 64-bit, default: 0)")
    # Keep the fuzzer dependencies out of other commands' startup.
    if sys.argv[1:2] == ["fuzz"]:
        from tools.checks.fuzz_differential import add_replay_options
        add_replay_options(fuzz_parser, fuzz_mode)
    fuzz_parser.add_argument("--count", type=int, help="Consecutive seeds to run (1–100, default: 1)")
    fuzz_parser.add_argument("--profile", choices=["mixed", "elision", "locals", "simd"],
                             help="Mixed programs (default), check-elision boundaries, reused locals, or integer "
                                  "SIMD operations")
    fuzz_parser.add_argument("--release", action="store_true", help="Use optimized Clang builds")
    fuzz_parser.add_argument("--json", action="store_true", help="Emit a machine-readable report and replay commands")
    s = sub.add_parser("profile", help="Measure a program's allocations or the compiler's phases", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("file")
    s.add_argument("--alloc", action="store_true", help="Allocations per call site and domain")
    s.add_argument("--functions", action="store_true",
                   help="Native release run: instructions, branches, faults, peak RSS, per-function share via perf")
    s.add_argument("--compiler", action="store_true", help="Compiler phase times for a native build of FILE")
    s.add_argument("--memory", action="store_true", help="With --compiler: tracemalloc peak (slows the compile)")
    s.add_argument("--backend", choices=["interpreter", "native", "both"], default="interpreter")
    s.add_argument("--json", action="store_true")
    s.add_argument("--steps", type=int, default=50_000_000)
    s = sub.add_parser("fix", help="Rewrite old spellings by a named rule, only where the emitted code stays the same", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("rule", nargs="?", help="A rule of --list, or syntax for all the new syntax forms")
    s.add_argument("paths", nargs="*", help="Files or directories (default: the current directory)")
    s.add_argument("--list", action="store_true", help="Print the rules and exit")
    s.add_argument("--check", action="store_true", help="Write nothing; list the places and exit 1 when there are any")
    s.add_argument("--diff", action="store_true", help="Write nothing; print the change")
    s = sub.add_parser("bench", help="Time repeated native executions of one output-only program",
                       formatter_class=DeferredColorHelpFormatter)
    s.add_argument("file", nargs="?", help=entry_help)
    s.add_argument("--repeat", type=int, required=True, help="Timed executions (1 to 100)")
    s.add_argument("--profile", choices=["hosted", "bounded"], help="Override the native executable profile")
    s.add_argument("--memory-limit", type=memory_limit_argument, metavar="BYTES",
                   help="Override the native allocation limit for each sample")
    s.add_argument("--json", action="store_true", help="Emit timings and output fingerprints")
    s = sub.add_parser("workspace", help="Apply a command to declared projects in manifest order",
                       formatter_class=DeferredColorHelpFormatter)
    actions = s.add_subparsers(dest="action", required=True, prog="crank workspace")

    def workspace_action(name, **options):
        child = actions.add_parser(name, formatter_class=DeferredColorHelpFormatter, **options)
        child.add_argument("--member", action="append", metavar="PATH",
                           help="Select an exact workspace member path (repeatable, defaults to all in manifest order)")
        return child

    workspace_action("check")
    for action in ("run", "test"):
        child = workspace_action(action)
        engines = ["interpreter", "native", "wasm", "direct-wasm"]
        child.add_argument("--backend", choices=engines + (["all"] if action == "test" else []),
                           default="interpreter")
        child.add_argument("--memory-limit", type=memory_limit_argument, metavar="BYTES")
    docs = workspace_action("doc")
    docs.add_argument("--target", dest="doc_target", choices=["native", "wasm", "windows-msvc"])
    benchmarks = workspace_action("bench")
    benchmarks.add_argument("--repeat", type=int, required=True, help="Timed executions per member (1 to 100)")
    benchmarks.add_argument("--profile", choices=["hosted", "bounded"])
    benchmarks.add_argument("--memory-limit", type=memory_limit_argument, metavar="BYTES")
    locks = workspace_action("lock", description="Verify selected members' lockfiles without writing anything.")
    locks.add_argument("--check", action="store_true", required=True,
                       help="Required: write nothing; exit 1 when a member's crank.lock is missing or would change")
    for child in (docs, benchmarks, locks):
        child.add_argument("--json", action="store_true", help="Report results by member in one JSON document")
    builds = workspace_action("build")
    builds.add_argument("--target", choices=["both", "native", "wasm"], default="both")
    builds.add_argument("--profile", choices=["hosted", "bounded", "freestanding"])
    builds.add_argument("--memory-limit", type=memory_limit_argument, metavar="BYTES")
    builds.add_argument("-o", "--output", help="Destination directory (default outputs/workspace at the workspace root)")
    for command, summary in (("new", "Create a project in a new directory"),
                             ("init", "Initialize an existing directory without replacing files")):
        s = sub.add_parser(command, help=summary, description=summary, formatter_class=DeferredColorHelpFormatter)
        s.add_argument("path", **({"nargs": "?", "default": "."} if command == "init" else {}),
                       help="Project directory" + (" (default: current directory)" if command == "init" else ""))
        s.add_argument("--name", help="Package name (default: directory name)")
    s = sub.add_parser("env", help="Show effective build settings, collections and host tools",
                       description="Inspect project defaults without compiling. Queries tool versions on PATH.",
                       allow_abbrev=False, formatter_class=DeferredColorHelpFormatter)
    s.add_argument("file", nargs="?", help=entry_help)
    s.add_argument("--target", choices=["both", "native", "wasm"], help="Resolve settings for this build target")
    s.add_argument("--profile", choices=["hosted", "bounded", "freestanding"], help="Override the resource profile")
    s.add_argument("--memory-limit", type=memory_limit_argument, metavar="BYTES", help="Override the byte limit")
    s.add_argument("--wasm-memory-pages", type=int, metavar="N", help="Override the default limit with fixed Wasm pages")
    s.add_argument("--collection", action="append", default=[], metavar="NAME=DIR", help="Override a named collection root")
    s.add_argument("--json", action="store_true", help="Print one JSON object with the schema crank.env")
    s = sub.add_parser("version", help="Print the toolchain revision and the compiler digest that crank.lock records",
                       description="Print the revision of this toolchain and the compiler line of crank.lock. "
                                   "Reads only the toolchain directory: REVISION when installed, .git in a checkout.",
                       formatter_class=DeferredColorHelpFormatter)
    s.add_argument("--json", action="store_true", help="Print one JSON object with the schema crank.version")
    s = sub.add_parser("publish", help="Publish a source package to a local registry", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("--registry", required=True, metavar="DIR")
    s.add_argument("--version", required=True, metavar="X.Y.Z")
    s.add_argument("--license", required=True, metavar="ID")
    s = sub.add_parser("add", help="Pin a local, Git or registry collection in this project", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("name", metavar="NAME")
    source = s.add_mutually_exclusive_group(required=True)
    source.add_argument("--registry", metavar="DIR", help="Local package registry")
    s.add_argument("--version", metavar="RANGE", help="Version requirement for --registry")
    source.add_argument("--git", metavar="URL", help="Fetch a pinned HTTPS repository or read a local Git directory")
    s.add_argument("--rev", metavar="COMMIT", help="Full 40-hex commit ID for --git")
    source.add_argument("--path", metavar="DIR", help="Local directory relative to the current directory")
    s.add_argument("--update", action="store_true", help="Refresh this collection's existing pin at the same path")
    s.add_argument("--dry-run", action="store_true", help="Check the candidate and preview changes without writing the project or fetching Git remotes")
    s.add_argument("--diff", action="store_true", help="With --dry-run, show proposed edits to crank.toml and crank.lock")
    s.add_argument("--json", action="store_true", help="With --dry-run, print one JSON object with the schema crank.add.preview")
    s = sub.add_parser("lock", help="Write crank.lock: the SHA-256 of every source file under each named root", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("path", nargs="?", default=".", help="The project folder, or a source file in it (default: the current folder)")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--graph", action="store_true", help="Trace local collection manifests and report conflicting roots without writing")
    mode.add_argument("--check", action="store_true", help="Write nothing and exit 1 when crank.lock is missing or would change")
    s.add_argument("--json", action="store_true", help="Report --check or --graph as one JSON object")
    s.add_argument("--collection", action="append", default=[], metavar="NAME=DIR",
                   help="Name a collection root; overrides crank.toml")
    s = sub.add_parser("sbom", help="Print the bill of materials: the package, the roots and files of crank.lock, the compiler and the unsafe places", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("path", nargs="?", default=".", help="The project folder, or its entry file (default: the current folder)")
    s.add_argument("--format", choices=["spdx", "cyclonedx"], default="spdx", help="SPDX 2.3 JSON (default) or CycloneDX 1.5 JSON")
    for option, what in (("--foreign-object", "PATH"), ("--foreign-bitcode", "PATH"), ("--link-library", "NAME")):
        s.add_argument(option, action="append", default=[], metavar=what, help="A native input of the build, listed as a use of extern by project (repeatable)")
    s.add_argument("--target", choices=["native", "wasm"],
                   help="The target whose files are read of a module that has one per target (default: native)")
    collection_arguments(s)
    sub.add_parser("demo", help="Run all examples, rejection cases, and cross-backend smoke checks", formatter_class=DeferredColorHelpFormatter)
    sub.add_parser("play", help="Interactive terminal explorer", formatter_class=DeferredColorHelpFormatter)
    sub.add_parser("lsp", help="Language server on stdio: diagnostics, navigation, hover, rename, completion and formatting", formatter_class=DeferredColorHelpFormatter)
    s = sub.add_parser("playground", help="Serve an editor on localhost", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("--port", type=int, default=8765)
    s = sub.add_parser("fmt", help="Rewrite files in the canonical layout", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("files", nargs="+")
    s.add_argument("--check", action="store_true", help="Change nothing; exit 1 when a file is not formatted")
    s.add_argument("--skip-invalid", action="store_true", help="Leave files with lexical or parse errors alone")
    s = sub.add_parser("guide", help="Print the offline Crank syntax guide", allow_abbrev=False,
                       formatter_class=DeferredColorHelpFormatter)
    s.add_argument("topic", choices=["skill"], nargs="?", help="Print the guide as an agent skill")
    s.add_argument("--install", action="store_true", help="Install the skill in the current project")
    s = sub.add_parser("api", help="Print the declarations that other modules can use", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("file", help="A source file, or a bundled module name such as core:fs or base:mem")
    s.add_argument("--json", action="store_true", help="Print the canonical interface and hashes, or the public summary with --contracts-only")
    api_view = s.add_mutually_exclusive_group()
    api_view.add_argument("--contracts-only", action="store_true", help="Show public declarations and documentation without bodies")
    api_view.add_argument("--declared", action="store_true", help="Leave out what the compiler infers from the bodies")
    api_view.add_argument("--effects", action="store_true", help="Show inferred may-effects beside function signatures")
    comparison = s.add_mutually_exclusive_group()
    comparison.add_argument("--check", metavar="FILE", help="Print nothing but the difference from this saved copy; exit 1 when there is one")
    comparison.add_argument("--compare", metavar="OLD_MODULE", help="Compare against earlier source, a file or a bundled module name, and exit 1 for removals or changes needing review")
    s.add_argument("--target", choices=["native", "wasm"],
                   help="The target whose files are read of a module that has one per target (default: the one in the name of FILE, or native)")
    collection_arguments(s)
    s = sub.add_parser("bindgen", help="Print Crank declarations for a C header, read through Clang", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("header", nargs="?", help="The C header; with --check, the one that FILE records unless given")
    s.add_argument("--match", default=".", metavar="PATTERN", help="Regular expression that the name of a function, type or constant must match (default: all)")
    s.add_argument("-o", "--output", metavar="FILE", help="Write here instead of printing")
    s.add_argument("--check", metavar="FILE", help="Print nothing; exit 1 (E324) when FILE differs from what its header and the project headers it includes give now, with the pattern and flags that FILE records")
    s.add_argument("--clang", default="clang")
    s.add_argument("--clang-flag", action="append", metavar="FLAG", help="Passed to Clang, for example -I or -D (repeatable)")
    s = sub.add_parser("report", help="List what a review asks for; unsafe: every unsafe block and extern \"C\" declaration", formatter_class=DeferredColorHelpFormatter)
    s.add_argument("what", choices=["unsafe"])
    s.add_argument("file")
    s.add_argument("--json", action="store_true", help="Print the places with the library and the permission of each")
    s.add_argument("--check", action="store_true", help="Exit 1 when [permissions] does not allow a place, reached or not")
    for option, what in (("--foreign-object", "PATH"), ("--foreign-bitcode", "PATH"), ("--link-library", "NAME")):
        s.add_argument(option, action="append", default=[], metavar=what, help="A native input of the build, listed as a use of extern by project (repeatable)")
    s.add_argument("--target", choices=["native", "wasm"],
                   help="The target whose files are read of a module that has one per target (default: native)")
    collection_arguments(s)
    s = sub.add_parser("explain", help="Explain a diagnostic with --explain CODE [--json]",
                       formatter_class=DeferredColorHelpFormatter)
    s.add_argument("code", metavar="CODE", help="Diagnostic code, for example E160")
    s.add_argument("--json", action="store_true", help="Print the explanation as one JSON document")
    s = sub.add_parser("bounds", help="Use --explain-checks FILE for suggestions on retained native bounds checks",
                       formatter_class=DeferredColorHelpFormatter)
    s.add_argument("file")
    s.add_argument("--json", action="store_true", help="Print the report as one JSON document")
    collection_arguments(s)
    if only is not None and only not in sub.names: return command_parser()
    return p, filter_parser, fuzz_parser, project_commands


def run_command(folders, words=None, stored=None):
    """Parse and run one command; folders holds the output folder it uses until the end."""
    started = time.perf_counter()
    # What follows "--" belongs to the program, options included.
    words, program_args = list(sys.argv[1:] if words is None else words), []
    # Only recognize leading aliases. A guest may receive these same words after --.
    explain_checks = words[:1] == ["--explain-checks"]
    if explain_checks:
        words[0] = "bounds"
    elif words[:1] == ["--explain"]:
        words[0] = "explain"
    elif words[:1] == ["--version"]:
        words[0] = "version"
    elif words and words[0].startswith("--explain="):
        words[:1] = ["explain", words[0].partition("=")[2]]
    if words[:1] in (["run"], ["snapshot"]) and "--" in words:
        program_args = words[words.index("--") + 1:]
        words = words[:words.index("--")]
    # An option in the first place (crank --help) is for the full parser.
    named = words[0] if words and not words[0].startswith("-") else None
    p, filter_parser, fuzz_parser, project_commands = command_parser(named)
    args = p.parse_args(words)
    if args.command == "guide":
        if args.install and not args.topic: p.error("--install requires guide skill")
        from crank_lang.tooling.offline_guide import run as show_guide
        return show_guide(args)
    if args.command == "api" and args.contracts_only and (args.check is not None or args.compare is not None):
        p.error("--contracts-only cannot be combined with --check or --compare")
    if args.command == "check" and args.budgets and (args.watch or args.cache != "off"):
        p.error("--budgets requires a fresh check without --watch or --cache on/verify")
    if args.command == "test" and args.selection_shadow is not None:
        if args.backend != "interpreter" or args.filter is not None or args.docs or args.coverage or args.native_coverage:
            p.error("--selection-shadow requires an unfiltered interpreter test without --docs or coverage")
    if args.command == "explain":
        from crank_lang.tooling.diagnostic_explanations import explain
        return explain(args.code, as_json=args.json)
    if args.command == "version":
        from crank_lang.tooling.version_info import version_command
        return version_command(ROOT, as_json=args.json)
    if args.command == "check" and args.watch:
        if stored is None:
            if args.cache != "off": p.error("--watch keeps its results in memory; leave out --cache")
            from crank_lang.tooling.check_watch import watch
            return watch(main, words, as_json=args.json)
        args.cache = "on"  # one round: the answer of --cache on, from the store in memory
    if args.command == "build":
        watch_compiler = vars(args).pop("watch_compiler")
        if args.watch:
            from crank_lang.tooling import build_watch
            if stored is None:
                if reason := build_watch.refusal(args, incremental=watch_compiler == "incremental"): p.error(reason)
                return build_watch.watch(main, words, incremental=watch_compiler == "incremental")
            args.target = "native"
            if args.native_artifact is None: args.native_artifact = "exe"
        else:
            if watch_compiler is not None: p.error("--watch-compiler requires --watch")
            if args.target is None: args.target = "both"
        del args.watch  # it names no other result
    native_lines = None

    def finish(result):
        """Print the result. The time of a check is the one of the whole command, loading and type checking included."""
        if args.command == "check":
            if args.json and result.get("issues"):
                from crank_lang.tooling.diagnostic_fixes import attach_fix
                attach_fix(args, result, source)
            result["milliseconds"] = round((time.perf_counter() - started) * 1000, 3)
        if not args.json: return display(result)
        print_json(args, result)
        return 0 if result["ok"] else 1

    def refused(*messages, issues=(), warnings=()):
        # A JSON client gets one object on standard output and nothing else; a failed check,
        # selection or build never produced a coverage bitmap either.
        if reports_one_json_object(args):
            details = [m.decode(errors="replace") if isinstance(m, bytes) else str(m) for m in messages]
            print_json(args, early_failure(args, details, issues, warnings, started))
        else:
            for message in messages: print(message, file=sys.stderr)
        return 1

    recorder = None
    # Taken out of the options: how to build names no other result.
    if args.command == "build" and (cache := vars(args).pop("cache")) != "off":
        from crank_lang.tooling.build_receipt import recorder_for
        recorder = recorder_for(args, folders, cache)
        # Before the compiler is imported: a build with nothing to do needs none of it.
        if recorder is not None and args.file is not None and recorder.repeat(): return 0
    from crank_lang.frontend.frontend import compile_source, Fault
    # A platform (target_files.PLATFORMS) is checked as the target it belongs to.
    platform = None
    if getattr(args, "target", None) == "windows-msvc": platform, args.target = args.target, "native"
    try:
        if args.command == "env":
            from crank_lang.tooling.env_command import env_command
            return env_command(ROOT, args)
        if args.command == "bench":
            from crank_lang.tooling.bench import bench_command
            return bench_command(args)
        if args.command == "workspace":
            from crank_lang.tooling.workspace import workspace_command
            try:
                return workspace_command(args)
            except (Fault, OSError, ValueError) as error:
                issue = f"error[{error.diagnostic.code}]: {error}" if isinstance(error, Fault) else str(error)
                if getattr(args, "json", False):
                    print(json_text(dict(ok=False, members=[], diagnostics=[issue])))
                    return 1
                return refused(issue)
        if args.command in ("new", "init"):
            from crank_lang.tooling.project_init import create_project, next_commands
            create_project(args.path, args.name, new=args.command == "new")
            print(f"Created crank.toml and main.crk in {args.path}")
            print("\n".join(["", "Next commands:", *("  " + line for line in next_commands(args.path))]))
            return 0
        if args.command in project_commands and args.file is None:
            from crank_lang.tooling.project_entry import project_entry
            try:
                args.file = str(project_entry(Path.cwd()))
            except (ValueError, OSError) as error:
                # check, run and test report it as any other early failure, in the handlers below.
                if args.command != "doc" or not getattr(args, "json", False):
                    raise
                print(json_text(dict(ok=False, diagnostics=[str(error)], items=[], examples=[])))
                return 1
            if recorder is not None and recorder.repeat(): return 0
        if args.command in ("api", "doc"):
            named = bundled_module_arguments(args)
            if named is not None: return named
        if args.command == "snapshot":
            from crank_lang.tooling.snapshot import snapshot
            return snapshot(args, program_args)
        if args.command == "run-wasi-filter":
            from crank_lang.tooling.wasm_held_streams import run_filter
            return run_filter(args, filter_parser)
        if args.command == "bindgen":
            from crank_lang.tooling.bindgen import main as bindgen
            return bindgen(args)
        if args.command == "fmt":
            from crank_lang.tooling.source_formatter import format_file
            return max(format_file(f, check=args.check, skip_invalid=args.skip_invalid) for f in args.files)
        if args.command == "verify":
            if args.phase == "docs" and not args.checked_docs:
                raise ValueError("--phase docs requires --checked-docs")
            if args.checked_docs and (args.shard_index is not None or args.shard_count is not None):
                raise ValueError("--checked-docs is collected by the coordinator and cannot be sharded explicitly")
            docs = {"checked_docs": args.checked_docs, "doc_evaluate": evaluate} if args.checked_docs else {}
            if args.parallel:
                if args.shard_index is not None or args.shard_count is not None or args.output_dir:
                    raise ValueError("--parallel chooses its own shards and output directories")
                from scripts.verify_parallel import run_parallel
                return run_parallel(args.phase, jobs=args.jobs, **docs)
            if args.jobs is not None:
                raise ValueError("--jobs requires --parallel")
            from tools.checks.conformance import verify
            return verify(args.phase, args.shard_index, args.shard_count, args.output_dir, **docs)
        if args.command == "fuzz":
            from tools.checks.fuzz_differential import run_cli, validate_replay_options, run_replay_cli
            validate_replay_options(fuzz_parser, args)
            if args.replay is not None:
                if args.count is not None or args.profile is not None:
                    fuzz_parser.error("--replay cannot use --count or --profile")
                return run_replay_cli(fuzz_parser, args)
            count = 1 if args.count is None else args.count
            return run_cli(args.seed or 0, count, args.profile or "mixed", args.release, args.json, args.minimize,
                           steps=args.steps, trials=args.trials)
        if args.command == "profile": return profile(args)
        if args.command == "fix":
            from crank_lang.tooling.source_fixes import fix, list_rules
            if args.list: return list_rules()
            if args.rule is None: p.error("fix needs a rule; crank fix --list shows them")
            if args.rule == "permissions":
                from crank_lang.tooling.fix_permissions import fix_permissions
                return fix_permissions(args.paths, check=args.check, diff=args.diff)
            return fix(args.rule, args.paths, check=args.check, diff=args.diff)
        if args.command == "test" and args.compiled_timeout_ms is not None:
            if not 1 <= args.compiled_timeout_ms <= 2_147_483_647:
                p.error("--compiled-timeout-ms must be between 1 and 2147483647")
            if args.backend == "interpreter":
                p.error("--compiled-timeout-ms requires a compiled backend or all. Use --steps for the interpreter.")
        if args.command == "test" and args.native_coverage:
            if args.backend != "native" or args.docs:
                p.error("--native-coverage requires --backend native without --docs")
            from crank_lang.tooling import native_coverage
            native_lines = native_coverage.NativeLines(args.file)
        if args.command == "doc":
            return doc_view(args, platform=platform)
        if args.command == "test" and args.check_items and not args.docs:
            p.error("--check-items requires --docs")
        if args.command == "test" and args.docs and args.strict_unsafe:
            raise ValueError("--strict-unsafe checks source files only, not --docs")
        if args.command == "test" and args.docs:
            from crank_lang.tooling.doc_tests import run as run_doc_tests
            return run_doc_tests([args.file], evaluate, compile_path, print, args.steps, as_json=args.json,
                                 backend=args.backend, text=args.filter, timeout_ms=args.compiled_timeout_ms,
                                 check_items=args.check_items)
        if args.command == "demo": return demo()
        if args.command == "play": return play()
        if args.command == "lsp":
            from crank_lang.tooling.lsp_server import serve
            return serve()
        if args.command == "playground":
            from crank_lang.tooling.playground import serve
            serve(args.port); return 0
        if args.command == "call":
            from crank_lang.backends.c.backend import native_call
            value=native_call(args.directory, args.name, args.args)
            if value is not None: print(format_value(value))
            return 0
        if args.command == "build":
            # One-shot process: its trees live until exit, so collections only re-traverse them.
            import gc
            gc.disable()
            from crank_lang.backends.shared.resource_profile import validate_wasm_memory_pages
            from crank_lang.tooling.project_entry import build_defaults
            args.profile, args.memory_limit = build_defaults(
                args.file, args.target, profile=args.profile, memory_limit=args.memory_limit,
                wasm_memory_pages=args.wasm_memory_pages)
            if args.reuse_direct and (args.target != "wasm" or args.wasm_backend != "direct" or not args.release
                                      or args.output is None or args.profile != "hosted" or args.component
                                      or args.no_trap or args.wasi or args.wasi_socket or args.memory_limit is not None
                                      or args.wasm_memory_pages is not None):
                raise ValueError("--reuse-direct requires --target wasm --wasm-backend direct --release -o DIR "
                                 "for a hosted core module without memory limits, --no-trap or --wasi")
            selection = None
            if args.borrowed_dispatch:
                from crank_lang.ir.ir import BorrowedDispatch
                selections = []
                for item in args.borrowed_dispatch:
                    trait, _, names = item.partition("=")
                    records = tuple(names.split(","))
                    if not all(name.isidentifier() for name in (trait, *records)):
                        raise ValueError("--borrowed-dispatch expects TRAIT=RECORD[,RECORD...]")
                    selections.append(BorrowedDispatch(trait, records))
                selection = tuple(selections)
            if args.parallel_io and (args.file_read_deadlines or args.parallel_file_reads or args.parallel_file_writes):
                raise ValueError("--parallel-io cannot be combined with --parallel-file-reads, "
                                 "--parallel-file-writes or --file-read-deadlines")
            if args.target != "native" or args.wasm_backend == "direct" or platform or args.emit or args.profile != "hosted":
                for enabled, flag in ((args.file_read_deadlines, "--file-read-deadlines"),
                                      (args.parallel_file_writes, "--parallel-file-writes"),
                                      (args.parallel_file_reads, "--parallel-file-reads"),
                                      (args.parallel_io, "--parallel-io")):
                    if enabled:
                        raise ValueError(f"{flag} requires hosted --target native without --emit c")
            if args.native_simd and (args.target != "native" or args.wasm_backend == "direct" or platform):
                raise ValueError("--native-simd requires --target native with the Clang backend")
            if platform is not None and not args.emit:
                raise ValueError(f"--target {platform} needs --emit c: this compiler writes the C for it and builds nothing")
            validate_wasm_memory_pages(args.wasm_memory_pages, args.target)
            if args.wasm_memory_pages is not None:
                if args.memory_limit is not None:
                    p.error("--wasm-memory-pages and --memory-limit cannot be combined; use --memory-limit")
                print("note: --wasm-memory-pages is deprecated; --memory-limit derives the Wasm page count",
                      file=sys.stderr)
            if args.wasm_fuse_try_push is not None and (args.target != "wasm" or args.wasm_backend != "direct"):
                raise ValueError("--wasm-fuse-try-push requires --target wasm --wasm-backend direct")
            if args.dwarf:
                if (args.target != "wasm" or args.wasm_backend != "direct" or args.release
                        or args.no_trap or args.profile != "hosted" or args.component):
                    raise ValueError("--dwarf requires a hosted debug build with --target wasm --wasm-backend direct without --component or --no-trap")
                args.line_table = True
            if args.line_table and (args.target != "wasm" or args.wasm_backend != "direct" or args.release):
                raise ValueError("--line-table requires --target wasm --wasm-backend direct without --release")
        if args.command in ("add", "publish"):
            from crank_lang.tooling.add_collection import add_command
            try:
                if args.command == "publish":
                    from crank_lang.tooling.registry import publish
                    return publish(args.registry, args.version, args.license)
                if args.json or args.dry_run or args.diff:
                    from crank_lang.tooling.add_collection import preview_command
                    return preview_command(args)
                if args.version is not None and args.registry is None:
                    raise ValueError("--version requires --registry")
                if args.git is not None:
                    from crank_lang.tooling.git_collection import add_git
                    return add_git(args.name, args.git, args.rev, update=args.update)
                if args.rev is not None:
                    raise ValueError("--rev requires --git")
                if args.registry is not None:
                    from crank_lang.tooling.registry import add_registry
                    return add_registry(args.name, args.registry, args.version, update=args.update)
                return add_command(args.name, args.path, update=args.update)
            except Fault as error:
                return refused(f"error[{error.diagnostic.code}]: {error}")
        if args.command == "lock":
            if args.graph:
                from crank_lang.tooling.collection_graph import graph_command
                return graph_command(args.path, as_json=args.json, flags=args.collection)
            from crank_lang.frontend.lockfile import lock_command, plain
            try:
                return lock_command(args.path, check=args.check, as_json=args.json, flags=args.collection)
            except Fault as error:
                # A manifest fault precedes loading any source for the program diagnostic renderer.
                for diagnostic in error.diagnostics:
                    print(plain(f"error[{diagnostic.code}]: {diagnostic.message}"), file=sys.stderr)
                return 2
        if args.collection:
            from crank_lang.frontend.modules import set_cli_collections
            set_cli_collections(args.collection)
        if getattr(args, "unlocked", False):
            from crank_lang.frontend.lockfile import set_unlocked
            set_unlocked(True)
            if args.command == "build" and args.release:
                print("warning: --release --unlocked builds from named roots that crank.lock does not pin", file=sys.stderr)
        if args.command == "sbom":
            from crank_lang.tooling.sbom import sbom_command
            linked = [(option, name) for option in ("--foreign-object", "--foreign-bitcode", "--link-library")
                      for name in getattr(args, option[2:].replace("-", "_"))]
            return sbom_command(args.path, args.format, args.target, linked)
        if stored is not None:
            from crank_lang.frontend.target_files import asked
            asked(args.file)
            if args.command == "build": stored.note_inputs(args)
        source = Path(args.file).read_text()
        if args.command == "run-wasm-workers":
            if args.wasm_backend == "direct":
                from crank_lang.backends.direct_wasm.wasm_worker_pool import run as run_wasm_workers
            else:
                from crank_lang.backends.c.wasm_tasks import run as run_wasm_workers
            _, checker, diagnostics, _ = compile_path(args.file, target="wasm")
            report_warnings(checker, source, args.file)
            if diagnostics:
                for d in diagnostics: print(d.render(source, args.file), file=sys.stderr)
                return 1
            grants = dict(read_files=args.read_file,
                          read_dirs=args.read_dir, write_dirs=args.write_dir,
                          stdin=args.stdin, stdout=args.stdout, stderr=args.stderr)
            print(run_wasm_workers(checker, timeout_ms=args.timeout_ms, workers=args.workers, **grants), end="")
            return 0
        if args.command == "api":
            from crank_lang.tooling.module_api import api
            return api(args.file, as_json=args.json, declared=args.declared, check=args.check,
                       target=args.target, effects=args.effects, compare=args.compare, label=args.file_label,
                       contracts_only=args.contracts_only)
        if args.command == "report":
            from crank_lang.tooling.unsafe_report import report_unsafe
            linked = [(option, name) for option in ("--foreign-object", "--foreign-bitcode", "--link-library")
                      for name in getattr(args, option[2:].replace("-", "_"))]
            return report_unsafe(args.file, as_json=args.json, target=args.target, linked=linked, check=args.check)
        if args.command == "bounds":
            from crank_lang.tooling.bounds_report import bounds_report
            if explain_checks:
                return bounds_report(args.file, as_json=args.json, explain=True)
            return bounds_report(args.file, as_json=args.json)
        if args.command == "tokens":
            _, parser, _, diagnostics = compile_source(source)
            print(json_text([vars(t) for t in parser.lossless], indent=2)); return 1 if diagnostics else 0

        def build_once(args, *, quiet=False, compiler_jobs=1, reproduce_output=None):
            # The build never reads the AST and lowers the checker once.
            from crank_lang.frontend.modules import _compile_path_owned
            if args.library_name is not None:
                from crank_lang.frontend.c_interop import validate_library_name
                validate_library_name(args.library_name)
            from crank_lang.frontend.target_files import require_target
            target = None if args.target == "both" else args.target
            checker = None if stored is None else stored.lowered(args, compiler_jobs)
            incremental = checker is not None
            if incremental:
                diagnostics, source_inputs = [], checker.source_inputs
            else:
                checker, diagnostics, source_inputs = _compile_path_owned(args.file, library_name=args.library_name, target=target,
                                                                           platform=platform, compiler_jobs=compiler_jobs)
            diagnostics = unsafe_policy(args, checker, diagnostics)
            checker.include_tests = False
            said = [] if quiet else render_warnings(checker, source, args.file)
            for line in said: print(line, file=sys.stderr)
            if recorder is not None: recorder.said = said
            if diagnostics:
                for d in diagnostics: print(d.render(source, args.file), file=sys.stderr)
                return None
            if args.emit:
                if args.target == "wasm" or args.threads: raise ValueError("--emit c writes C for a native build: drop --target wasm and --threads")
                args.target = "native"
            if args.native_artifact == "static": args.target = "native"
            require_target(checker, args.target, wasi=args.wasi, wasi_socket=args.wasi_socket, profile=args.profile, component=args.component)
            if args.check_items:
                faults = project_item_doc_diagnostics(args.file, source_inputs, target=target, platform=platform)
                if faults:
                    for fault in faults: print(item_doc_message(fault), file=sys.stderr)
                    return None
            own = args.output is None
            if own:
                from crank_lang.tooling.run_folders import build_folder
                args.output = recorder.own_folder() if recorder is not None else folders.enter_context(build_folder(args.file))
            if args.component and args.target != "wasm":
                raise ValueError("--component requires --target wasm")
            if args.foreign_header and args.target != "native":
                raise ValueError("--foreign-header requires --target native")
            if args.foreign_object and (args.target != "native" or args.wasm_backend == "direct"):
                raise ValueError("--foreign-object requires --target native with the Clang backend")
            if args.link_library and (args.target != "native" or args.wasm_backend == "direct"):
                raise ValueError("--link-library requires --target native with the Clang backend")
            if args.foreign_bitcode and (args.target != "native" or args.wasm_backend == "direct"):
                raise ValueError("E320: --foreign-bitcode requires --target native with the Clang backend")
            if recorder is not None:
                if not quiet: recorder.begin(args.output)
            elif sys.platform == "linux" and not quiet:
                from crank_lang.backends.shared.build_files import without_receipt
                folders.enter_context(without_receipt(args.output, own))
            if args.wasm_backend == "direct":
                if args.target != "wasm":
                    raise ValueError("Direct Wasm requires --target wasm")
                if args.native_artifact is not None:
                    raise ValueError("--native-artifact requires --target native or both")
                if args.native_lto not in {"auto", "none"}:
                    raise ValueError("--native-lto requires --target native or both")
                if args.target_cpu is not None:
                    raise ValueError("--target-cpu requires --release and --target native or both")
                from crank_lang.backends.direct_wasm.direct_wasm import build

                reuse_key = None

                def recompile(implicit_modules):
                    nonlocal reuse_key
                    # A second lowering discovered an extra input after lookup.
                    reuse_key = None
                    checker, diagnostics, _ = _compile_path_owned(args.file, implicit_modules, args.library_name, target)
                    if diagnostics:
                        raise ValueError("bundled module failed to check: " + diagnostics[0].render(source, args.file))
                    checker.include_tests = False
                    return checker
                if checker.printed_float_widths:
                    # Known from checking: lower and emit once, with the formatter in.
                    from crank_lang.backends.direct_wasm.direct_wasm import FLOAT_FORMATTER_MODULE
                    checker = recompile((FLOAT_FORMATTER_MODULE,))
                if args.reuse_direct and not quiet and not args.verify_ir:
                    from crank_lang.backends.direct_wasm import artifact_reuse
                    reuse_key = artifact_reuse.identity(args, checker)
                    found = artifact_reuse.lookup(args.output, reuse_key)
                    if found is not None:
                        from crank_lang.support.compiler_profile import active
                        if active(): active().add_counter("direct_artifacts_reused")
                        return found
                artifacts, _ = build(checker, args.output, profile=args.profile,
                                     wasm_memory_pages=args.wasm_memory_pages, memory_limit=args.memory_limit,
                                     fuse_try_push=args.wasm_fuse_try_push is not False,
                                     borrowed_dispatch=selection,
                                     _owned_lowering=True, no_trap=args.no_trap, wasi=args.wasi, wasi_socket=args.wasi_socket, recompile=recompile,
                                     trap_reports=not args.release, component=args.component, line_table=args.line_table, dwarf=args.dwarf,
                                     wasm_simd=False if args.scalar else None,
                                     build_facts=args.release or args.build_facts)
                if reuse_key is not None:
                    artifact_reuse.remember(args.output, reuse_key, artifacts)
            else:
                from crank_lang.backends.c import backend
                from crank_lang.backends.c.backend import build
                if args.threads < 0: raise ValueError("--threads takes a count of at least 0")
                if not (args.parallel_file_reads or args.parallel_file_writes or args.parallel_io):
                    backend.NATIVE_THREADS = args.threads
                artifacts, _ = build(checker, args.output, args.target, args.release,
                                     native_artifact=args.native_artifact, profile=args.profile,
                                     file_read_deadlines=args.file_read_deadlines,
                                     parallel_file_threads=args.threads if args.parallel_file_reads else None,
                                     parallel_io_threads=args.threads if args.parallel_io else None,
                                     parallel_write_threads=args.threads if args.parallel_file_writes else None,
                                     native_simd=False if args.scalar else args.native_simd, borrowed_dispatch=selection,
                                     wasm_memory_pages=args.wasm_memory_pages, native_lto=args.native_lto,
                                     foreign_objects=args.foreign_object, source_inputs=source_inputs,
                                     _owned_lowering=True, target_cpu=args.target_cpu, wasi=args.wasi, wasi_socket=args.wasi_socket,
                                     foreign_headers=args.foreign_header, no_trap=args.no_trap,
                                     foreign_bitcode=args.foreign_bitcode, link_libraries=args.link_library, emit=args.emit,
                                     memory_limit=getattr(args, "memory_limit", None), component=args.component,
                                     build_facts=args.release or args.build_facts, compiler_jobs=compiler_jobs,
                                     _module_store=stored.store if incremental else None,
                                     _reproduce_output=reproduce_output,
                                     _watch_libraries=None if stored is None else stored.library_paths,
                                     _publish=None if stored is None else stored.install)
            if not quiet:  # W300 and W330 are found when the program is lowered
                late = [line for line in render_warnings(checker, source, args.file) if line not in said]
                for line in late: print(line, file=sys.stderr)
                said += late
            # What the linker finds for a library of the system is not in a receipt, so such a build runs again.
            if recorder is not None and not quiet and not getattr(checker, "c_inputs", ()):
                recorder.finish(args.output, artifacts, checker.source_inputs,
                                tools=args.wasm_backend != "direct" and not args.emit,
                                facts=(args.release or args.build_facts))
            return artifacts

        def verified_build(args, *, quiet=False, compiler_jobs=1, reproduce_output=None):
            options = dict(quiet=quiet, compiler_jobs=compiler_jobs, reproduce_output=reproduce_output)
            if not args.verify_ir:
                return build_once(args, **options)
            from crank_lang.ir.pass_verify import verification
            target = args.target
            if args.wasm_backend == "direct":
                target = "direct-wasm"
            elif args.emit or args.native_artifact == "static":
                target = "native"
            with verification(target):
                return build_once(args, **options)

        if args.command == "build":
            # Taken out of the options: it does not name another result, so no reuse key may hold it. The repeat
            # of --reproduce-check is serial, and so also compares both ways to compile.
            compiler_jobs = vars(args).pop("compiler_jobs")
            if args.reproduce_check:
                args.build_facts = True
                # build_once resolves the target and output in place. Start both
                # checks from the same user options, including implicit targets.
                repeat = argparse.Namespace(**vars(args))
            artifacts = verified_build(args, compiler_jobs=compiler_jobs)
            if artifacts is None: return 1
            if args.reproduce_check:
                from tempfile import TemporaryDirectory
                from crank_lang.backends.c.build_facts import check_reproduction
                with TemporaryDirectory(prefix="crank-reproduce-") as folder:
                    repeat.output = Path(folder)
                    second = verified_build(repeat, quiet=True, reproduce_output=Path(args.output).resolve())
                    if second is None: return 1
                    check_reproduction(artifacts, second)
            for path in artifacts: print(path)
            return 0
        cached = None
        if args.command == "check" and not args.strict_unsafe and args.cache != "off" and not args.explain_generics and getattr(args, "target", None) is None:
            cached = check_from_cache(args, source, stored)
            if cached is not None and args.cache == "on": return finish(cached)
        selected=getattr(args,"backend","interpreter")
        linked = {"foreign_objects": getattr(args, "foreign_object", ()), "link_libraries": getattr(args, "link_library", ())}
        if any(linked.values()) and selected != "native":
            raise ValueError("--foreign-object and --link-library require --backend native")
        if getattr(args, "coverage", False) and selected not in {"interpreter", "all"}:
            raise ValueError("--coverage requires --backend interpreter or all")
        # The interpreter runs the files for native, or for the target in the name of args.file.
        target = {"interpreter": getattr(args, "target", None), "native": "native", "all": "native"}.get(selected, "wasm")
        # Budget reports need the checked trees after lowering.
        owned = args.command == "check" and not args.strict_unsafe and not args.budgets
        if owned:
            from crank_lang.frontend.modules import _compile_path_owned
            ast = None
            checker, diagnostics, sources = _compile_path_owned(args.file, target=target, platform=platform,
                                                                reached_only=not args.explain_generics)
        else: ast, checker, diagnostics, sources = compile_path(args.file, target=target, platform=platform,
                                                                reached_only=args.command in {"run", "test"})
        if args.command == "check": diagnostics = check_target_imports(checker, diagnostics, target)
        diagnostics = unsafe_policy(args, checker, diagnostics)
        checker.testing = args.command == "test"  # crank test does not limit the project itself
        # Checked for native alone, a program may use C, which the interpreter refuses (E212).
        checker.native_only = target == "native" or checker.target_files is not None and checker.target_files[0] == "native"
        if selected!="interpreter" and args.command in {"run","test"}:
            if not (selected == "all" and args.command == "test"): report_warnings(checker, source, args.file)
            if diagnostics:
                return refused(*(d.render(source, args.file) for d in diagnostics), issues=[d.issue() for d in diagnostics],
                               warnings=render_warnings(checker, source, args.file) if selected == "all" else ())
            if args.command=="test":
                from crank_lang.tooling.run_tests import cases, run_compiled, select
                chosen, selection = select(cases([n for n in checker.program.children if n.kind=="test"], args.file),
                                           args.filter, args.file)
            from crank_lang.backends.c.backend import build
            from crank_lang.tooling.child_process import no_core_dump
            checker.program_only = True
            checker.include_tests = args.command == "test"
            from crank_lang.tooling.run_folders import run_folder
            folder=folders.enter_context(run_folder(args.file))
            # A module with a file per target makes crank test --backend all compile a program for each.
            wasm_checker, wasm_folder = checker, folder
            if selected == "all" and checker.target_files:
                _, wasm_checker, wasm_diagnostics, _ = compile_path(args.file, target="wasm", reached_only=True)
                wasm_diagnostics = unsafe_policy(args, wasm_checker, wasm_diagnostics)
                if wasm_diagnostics:
                    return refused(*(d.render(source, args.file) for d in wasm_diagnostics),
                                   issues=[d.issue() for d in wasm_diagnostics])
                wasm_checker.testing = wasm_checker.program_only = wasm_checker.include_tests = True
                wasm_folder = folder / "wasm"
            if selected == "direct-wasm":
                from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
                folder = folder / "direct-wasm"
                _,manifest=build_direct(checker,folder,memory_limit=args.memory_limit,trap_reports=True,wasm_simd=False)
            else:
                separate = wasm_checker is not checker
                _,manifest=build(checker,folder,target="both" if selected=="all" and not separate else "native" if separate else selected,
                                 memory_limit=getattr(args, "memory_limit", None),_native_lines=native_lines,native_simd=False,**linked)
                wasm_manifest = build(wasm_checker,wasm_folder,target="wasm",memory_limit=args.memory_limit)[1] if separate else manifest
            if args.command=="run":
                import subprocess
                from crank_lang.backends.c.native_build import host_target
                cmd=[str(folder/host_target().program_name)] if selected=="native" else ["node",str(ROOT/"runtime/js/wasm-call.mjs"),str(folder),"__run"]
                status = subprocess.run([*cmd,*program_args],timeout=30,
                                        preexec_fn=no_core_dump if os.name == "posix" else None).returncode
                # Windows returns a positive exception status for a native trap.
                from crank_lang.tooling.run_tests import native_trap_status
                return 1 if status < 0 or (selected == "native" and native_trap_status(status)) else status
            # Under --json the lines of the compiled backends join the interpreter's result instead of the terminal.
            as_json, heard = (selected == "all" or native_lines is not None) and args.json, []
            def show(text, end="\n"):
                if as_json: heard.append(text + end)
                else: print(text, end=end, flush=True)
            def show_error(text, end="\n"): print(text, end=end, file=sys.stderr, flush=True)
            failed, status = [], 0
            if selected=="all":
                result=evaluate(source,"test",args.file,args.steps,(ast,checker,diagnostics),
                                memory_limit=args.memory_limit,test_filter=args.filter,coverage=args.coverage)
                status=result.get("exit_code",0 if result["ok"] else 1) if as_json else display(result,failures=False)
                failed+=result.get("failed",())
            elif selection: show(selection)
            elif not chosen: show(f"no tests: {args.file} declares no test blocks")
            for backend in (["native","wasm"] if selected=="all" else [selected]):
                at = (wasm_folder, wasm_manifest) if selected == "all" and backend == "wasm" else (folder, manifest)
                failed+=run_compiled(backend,*at,chosen,show,show_error,timeout_ms=args.compiled_timeout_ms,
                                     native_lines=native_lines)
            if native_lines is not None:
                report = native_lines.report()
                result = {"output": [], "native_coverage": report}
                for line in native_coverage.render(report): show(line)
            if selected=="all":
                from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
                try: _,manifest=build_direct(wasm_checker,folder/"direct-wasm",memory_limit=args.memory_limit,trap_reports=True,wasm_simd=False)
                except Fault as e:
                    if e.diagnostic.code != "W001": raise
                    show(f"SKIP [direct-wasm] {e.diagnostic.render(source,args.file).splitlines()[0]}")
                else:
                    failed += run_compiled("direct-wasm", folder/"direct-wasm", manifest, chosen, show, show_error,
                                           timeout_ms=args.compiled_timeout_ms)
            if as_json:
                result["output"] += "".join(heard).splitlines()
                result["failed"], result["ok"] = failed, not (failed or status)
                print(json_text(result))
                return 1 if failed or status else 0
            show_failures(failed)
            return also_doc_examples(args, 1 if failed or status else 0)
        result = evaluate(source, args.command, args.file, args.steps, (ast,checker,diagnostics), sys.stdin.buffer.read,
                          memory_limit=getattr(args, "memory_limit", None), test_filter=getattr(args, "filter", None), program_args=program_args,
                          coverage=getattr(args, "coverage", False), live_stdio=args.command == "run" and not args.json, owned=owned,
                          selection_shadow=getattr(args, "selection_shadow", None))
        doc_sources = [(sources, target)]
        budget_views = []
        if args.command == "check" and result["ok"] and target is None and checker.target_files:
            result = check_other_targets(args, source, checker, result, doc_sources, budget_views)
        if cached is not None and any(cached[key] != result[key] for key in ("ok", "output", "diagnostics", "warnings")):
            if not args.json: finish(result)
            raise ValueError("the check cache gave another answer than the ordinary check; please report this")
        if args.command == "check" and args.check_items and result["ok"]:
            attach_item_doc_diagnostics(result, (
                fault for inputs, target in doc_sources
                for fault in project_item_doc_diagnostics(args.file, inputs, target=target, platform=platform)
            ))
        if args.command == "check" and args.budgets and result["ok"]:
            from crank_lang.tooling.project_budgets import apply_budgets
            if budget_views:
                reports = {}
                for name, view, inputs in [(checker.target_files[0], checker, sources), *budget_views]:
                    apply_budgets(args.file, view, inputs, result, as_json=args.json, target=name, multi_target=True)
                    reports[name] = result["budgets"]
                result["budgets"] = reports
            else:
                from crank_lang.frontend.target_files import file_target
                apply_budgets(args.file, checker, sources, result, as_json=args.json,
                              target=target or file_target(args.file))
        if getattr(args, "explain_generics", False):
            result["output"][:0] = [f"{token.file or args.file}:{token.line}: {call}" for token, call in getattr(checker, "inferred_calls", ())]
        status = finish(result)
        return status if args.json else also_doc_examples(args, status)
    except Fault as e:
        return refused(*(d.render(source, args.file) for d in e.diagnostics), issues=[d.issue() for d in e.diagnostics])
    except subprocess_errors("CalledProcessError") as e:
        return refused(e.stderr or str(e))
    except (OSError, ValueError, *subprocess_errors("TimeoutExpired")) as e:
        return refused(f"error: {e}")
    except KeyboardInterrupt:
        if stored is not None: raise  # it ends the watch, not one round
        print("\nStopped.", file=sys.stderr); return 130

def open_closed_streams():
    """Put the null device where the caller closed a standard stream: the next file opened would get its
    descriptor, and print would write into that file."""
    for number, name in enumerate(("stdin", "stdout", "stderr")):
        if getattr(sys, name) is None:
            null = os.open(os.devnull, os.O_RDWR)
            if null != number:
                os.dup2(null, number)
                os.close(null)
            os.set_inheritable(number, True)
            setattr(sys, name, open(number, "w" if number else "r"))


def run():
    """Run the command line and exit with its status (the crank entry script calls this)."""
    open_closed_streams()
    from crank_lang.support.compiler_profile import install_from_environment, phase
    # The outer CLI consumes the opt-in setting; subprocesses cannot overwrite it.
    try:
        profiler = install_from_environment()
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
    try:
        with phase("compiler invocation"):
            code = main()
    except SystemExit as error:
        code = error.code if isinstance(error.code, int) else (0 if error.code is None else 1)
        if profiler is not None:
            profiler.finish("complete" if code == 0 else "failed", code)
        raise
    except BaseException:
        if profiler is not None:
            profiler.finish("error", None)
        raise
    else:
        if profiler is not None:
            profiler.finish("complete" if code == 0 else "failed", code)
        sys.exit(code)


if __name__ == "__main__":
    run()
