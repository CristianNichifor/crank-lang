"""crank test --docs: the fenced examples of documents and of /// comments.

An example is a fenced block whose info string is `crk test`. One with a main
is run, one with test blocks has them run, and any other is only checked;
`crk test no-run` is only checked whatever it holds. The expected output of a
run is the `text` block that directly follows the example, or else its
`// output: ...` comments in order; without either only success is required.
Plain `crk` blocks stay untested, because most of them are fragments.
"""
from dataclasses import dataclass
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from crank_lang.frontend.frontend import Fault

_FENCE = re.compile(r"^\s*(```+|~~~+)\s*(.*?)\s*$")
_OUTPUT = re.compile(r"// output: ?(.*)$")
_MAIN = re.compile(r"^(?:export\s+)?fn main\b", re.M)
_TEST = re.compile(r'^test "', re.M)
_FILE = re.compile(r"^// file: (\S+\.crk)\s*$")
_DOC = re.compile(r"^\s*/// ?(.*)$")
ROOT = Path(__file__).resolve().parents[2]
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")
_SKIPPED = {".git", ".worktrees", "node_modules", "__pycache__"}


@dataclass(frozen=True)
class Example:
    file: str
    line: int  # of the first line of code
    source: str
    run: bool
    expected: str | None  # None: any output passes
    stdin: bytes | None = None  # what the program reads; None is no input
    name: str = "example.crk"
    others: tuple = ()  # (name, text) of the files beside the program
    fence: tuple[int, int] | None = None  # original opening and closing lines

    @property
    def actions(self):
        """What crank does with it, in order."""
        if not self.run: return ("check",)
        found = [action for action, pattern in (("run", _MAIN), ("test", _TEST)) if pattern.search(self.source)]
        return tuple(found) or ("check",)


def _blocks(lines):
    """(info words, first line index, lines) of every closed fenced block."""
    found, index = [], 0
    while index < len(lines):
        opened = _FENCE.match(lines[index])
        index += 1
        if not opened: continue
        start = index
        while index < len(lines):
            closed = _FENCE.match(lines[index])
            if closed and closed[1].startswith(opened[1]) and not closed[2]: break
            index += 1
        else: break  # an open fence holds no example
        found.append((opened[2].split(), start, lines[start:index]))
        index += 1
    return found


def _dedent(lines):
    width = min((len(line) - len(line.lstrip()) for line in lines if line.strip()), default=0)
    return [line[width:] for line in lines]


def _examples(file, numbered):
    """The examples in (line number, text) pairs that read as one document."""
    lines = [text for _, text in numbered]
    blocks = _blocks(lines)
    found = []
    for position, (info, start, body) in enumerate(blocks):
        if info[:2] != ["crk", "test"]: continue
        unknown = [word for word in info[2:] if word != "no-run"]
        if unknown:
            raise ValueError(f"{file}:{numbered[start - 1][0]}: unknown example option {unknown[0]!r} (the only one is no-run)")
        expected = stdin = None
        end = start + len(body)  # the closing fence of the last block that belongs to the example
        for following in blocks[position + 1:position + 3]:
            if any(line.strip() for line in lines[end + 1:following[1] - 1]): break
            if following[0] == ["input"] and stdin is None and expected is None:
                stdin = "".join(line + "\n" for line in _dedent(following[2])).encode()
            elif following[0] == ["text"] and expected is None: expected = "\n".join(_dedent(following[2]))
            else: break
            end = following[1] + len(following[2])
        if expected is None:
            comments = [match[1] for match in map(_OUTPUT.search, body) if match]
            if comments: expected = "\n".join(comments)
        # A "// file: name.crk" line starts another file; the last one is the program.
        parts = [["example.crk", 0, []]]
        for offset, text in enumerate(_dedent(body)):
            header = _FILE.match(text)
            if header:
                if not any(line.strip() for line in parts[-1][2]): parts.pop()
                parts.append([header[1], offset + 1, []])
            else: parts[-1][2].append(text)
        name, offset, root = parts[-1]
        # Every file keeps its line numbers from the document.
        others = tuple((other, "\n" * (numbered[start - 1][0] + at) + "\n".join(lines) + "\n") for other, at, lines in parts[:-1])
        found.append(Example(str(file), numbered[start - 1][0] + 1 + offset, "\n".join(root) + "\n",
                             "no-run" not in info, expected, stdin, name, others,
                             fence=(numbered[start - 1][0], numbered[start + len(body)][0])))
    return found


def examples(path):
    """The examples of one .md document or of the /// comments of one .crk file."""
    path = Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    if path.suffix != ".crk": return _examples(path, list(enumerate(lines, 1)))
    found, comment = [], []
    for number, text in [*enumerate(lines, 1), (0, "")]:
        doc = _DOC.match(text)
        if doc: comment.append((number, doc[1]))
        elif comment:
            found += _examples(path, comment)
            comment = []
    return found


def files(paths):
    """The documents and source files under the paths, in a fixed order."""
    found = []
    for path in map(Path, paths):
        if path.is_dir():
            found += sorted(p for p in path.rglob("*") if p.suffix in {".md", ".crk"} and p.is_file()
                            and not _SKIPPED.intersection(p.relative_to(path).parts))
        elif path.is_file(): found.append(path)
        else: raise ValueError(f"{path}: no such file or folder")
    return found


def _in_document(text, example, folder):
    """The text with the files of the example named as the document."""
    for name in (example.name, *(name for name, _ in example.others)):
        text = text.replace(str(folder / Path(name).name), example.file)
    return text


def _same(printed, expected):
    clean = lambda text: [line.rstrip() for line in text.strip("\n").splitlines()]
    return clean(printed) == clean(expected)


def _compiled(example, action, path, backend, *, steps, timeout_ms):
    """(ok, output) of crank ACTION on a compiled backend, in a process of its own."""
    command = [sys.executable, str(ROOT / "crank"), action, str(path), "--backend", backend]
    if action == "test":
        if backend == "all": command.extend(["--steps", str(steps)])
        if timeout_ms is not None: command.extend(["--compiled-timeout-ms", str(timeout_ms)])
    done = subprocess.run(command, input=example.stdin or b"", capture_output=True, timeout=300)
    text = done.stdout.decode(errors="replace")
    return done.returncode == 0, text if done.returncode == 0 and action == "run" else text + done.stderr.decode(errors="replace")


def _check_test_permissions(path, compile_path, target, allowed):
    """Apply the documentation policy to roots that ordinary project tests exempt."""
    from crank_lang.frontend.modules import source_libraries
    from crank_lang.ir.ir import lower
    from crank_lang.semantics.host_uses import HostUses, display_chain, library_roots

    _, checker, diagnostics, _ = compile_path(path, target=target)
    if diagnostics:
        return diagnostics
    checker.program_only = checker.include_tests = True
    program = lower(checker)
    _, roots = library_roots(program)
    libraries = source_libraries(checker)
    return [Fault("E410", f"checked documentation uses {use}, which its permissions do not allow; call chain: "
                  + " -> ".join(display_chain(program, libraries, chain)), node.token).diagnostic
            for use, (chain, node) in HostUses(program).charged(roots).items() if use not in allowed]


def failure(example, evaluate, compile_path, steps=200_000, backend="interpreter", *, timeout_ms=None,
            allowed_stdio=None):
    """Why the example fails, or None. The source keeps its line numbers from the document.

    A check is the same on every backend. With all, a run is compared on each of
    the four and the tests run as crank test --backend all does.
    """
    if allowed_stdio is not None:
        names = [example.name, *(name for name, _ in example.others)]
        if any(Path(name).name != name or any(ch in name for ch in "/\\:") for name in names):
            return "checked example file names must be local basenames"
        if len(set(names)) != len(names):
            return "checked example file names must be unique"
    padded = "\n" * (example.line - 1) + example.source
    with tempfile.TemporaryDirectory() as temporary:
        # The compiler reports canonical paths, including expanded Windows 8.3 names.
        path = Path(temporary).resolve() / example.name
        path.write_text(padded)
        if allowed_stdio is not None:
            (path.parent / "crank.toml").write_text(
                "[permissions]\nproject = " + json.dumps(sorted(allowed_stdio)) + "\n", encoding="utf-8")
        for name, text in example.others: (path.parent / Path(name).name).write_text(text)
        # The modules beside the document, so that an example can import them.
        for sibling in Path(example.file).parent.glob("*.crk"):
            if not (path.parent / sibling.name).exists(): shutil.copy(sibling, path.parent)
        if allowed_stdio is not None and ("test" in example.actions or "check" in example.actions):
            targets = ("native", "wasm") if "test" in example.actions and backend == "all" else ("native",)
            for target in targets:
                try:
                    diagnostics = _check_test_permissions(path, compile_path, target, allowed_stdio)
                except Fault as fault:
                    diagnostics = [fault.diagnostic]
                if diagnostics:
                    detail = "\n".join(fault.render(padded, example.file) for fault in diagnostics)
                    return _in_document(f"check failed [{target}]\n{detail}", example, path.parent).rstrip()
        for action in example.actions:
            try: ast, checker, diagnostics, _ = compile_path(path)
            except Fault as fault:
                return _in_document(f"{action} failed\n{fault.diagnostic.render(padded, example.file)}", example, path.parent).rstrip()
            checker.testing = action == "test" and allowed_stdio is None
            result = evaluate(padded, action, str(path), steps, (ast, checker, diagnostics),
                              io.BytesIO(example.stdin or b"").read, test_filter=None)
            printed = "\n".join(result["output"])
            if not result["ok"] or result.get("failed"):
                # A failed test's line already holds its diagnostic.
                reasons = [line.strip() for line in result.get("failed", ())] or result["diagnostics"]
                detail = "\n".join([*reasons, *([printed] if printed and action == "run" else [])])
                return _in_document(f"{action} failed\n{detail}", example, path.parent).rstrip()
            if action == "run" and example.expected is not None and not _same(printed, example.expected):
                return f"output differs\n--- expected\n{example.expected.strip()}\n--- printed\n{printed.strip()}"
        for action in example.actions:
            if action == "check" or backend == "interpreter": continue
            every_compiled = backend == "all" and (action == "run" or allowed_stdio is not None)
            for compiled in BACKENDS[1:] if every_compiled else [backend]:
                ok, printed = _compiled(example, action, path, compiled, steps=steps, timeout_ms=timeout_ms)
                if not ok: return _in_document(f"{action} failed [{compiled}]\n{printed}", example, path.parent).rstrip()
                if action == "run" and example.expected is not None and not _same(printed, example.expected):
                    return f"output differs [{compiled}]\n--- expected\n{example.expected.strip()}\n--- printed\n{printed.strip()}"
    return None


def run(paths, evaluate, compile_path, show, steps=200_000, as_json=False, backend="interpreter", text=None,
        silent_when_none=False, *, timeout_ms=None, check_items=False):
    """Run every example under the paths; the exit status. as_json shows one object instead of lines."""
    records = []
    documents = files(paths)
    found, items, diagnostics, details = [], [], [], {}
    if check_items:
        from crank_lang.tooling.item_docs import check
    for file in documents:
        if check_items and file.suffix == ".crk":
            checked, faults, attached = check(file)
            items.extend(checked)
            diagnostics.extend(faults)
            for example, detail in attached:
                found.append(example)
                details[example.file, example.line] = detail
        else:
            found.extend(examples(file))
    if check_items and not as_json:
        for fault in diagnostics:
            show("{file}:{line}:{column}: error[{code}]: {message}".format(**fault))
        show(f"{len(items)} item doc blocks checked, {len(diagnostics)} errors")
    if silent_when_none and not found and not diagnostics: return 0
    selected = [example for example in found if text is None or text in f"{example.file}:{example.line}"]
    if found and not selected:
        raise ValueError(f"--filter {text!r} matches none of the {len(found)} doc examples (it is compared with FILE:LINE)")
    for example in selected:
        reason = failure(example, evaluate, compile_path, steps, backend, timeout_ms=timeout_ms)
        records.append({"file": example.file, "line": example.line, "actions": list(example.actions),
                        "ok": reason is None, "reason": reason,
                        **details.get((example.file, example.line), {})})
        if reason is not None and not as_json:
            show(f"FAIL {example.file}:{example.line}: " + reason.replace("\n", "\n  "))
    passed = sum(record["ok"] for record in records)
    ok = passed == len(records) and not diagnostics
    if as_json:
        result = {"ok": ok, "passed": passed, "total": len(records), "examples": records}
        if check_items: result.update(items=items, diagnostics=diagnostics)
        show(json.dumps(result))
    else: show(f"{passed}/{len(records)} doc examples passed")
    return 0 if ok else 1


def checked_report(paths, evaluate, compile_path, *, root):
    """Run each attached example identity once, with only captured stdio."""
    from crank_lang.frontend.modules import PROJECT_COLLECTION, load_permissions
    from crank_lang.tooling.item_docs import check

    root = Path(root).resolve()
    documents = sorted({path.resolve() for path in files(paths) if path.suffix == ".crk"})
    records, diagnostics, identities = [], [], set()
    for path in documents:
        _, faults, attached = check(path)
        diagnostics.extend(faults)
        if not attached: continue
        limits = load_permissions(path)
        permitted = {"input", "output"} if limits is None else set(dict(limits.limits).get(PROJECT_COLLECTION, ()))
        logical_file = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()
        for example, detail in attached:
            identity = {**detail["id"], "file": logical_file}
            key = tuple(identity[name] for name in ("file", "kind", "name", "occurrence", "ordinal"))
            if key in identities:
                raise ValueError(f"duplicate checked documentation identity: {identity}")
            identities.add(key)
            stdio = {"output"}
            if example.stdin is not None: stdio.add("input")
            try:
                reason = failure(example, evaluate, compile_path, backend="all", allowed_stdio=stdio & permitted)
            except subprocess.TimeoutExpired as error:
                reason = f"compiled example timed out after {error.timeout}s"
            records.append({**detail, "id": identity, "actions": list(example.actions),
                            "ok": reason is None, "reason": reason})
    passed = sum(record["ok"] for record in records)
    return {"format": "unified.verify-docs.v1", "ok": passed == len(records) and not diagnostics,
            "passed": passed, "total": len(records), "examples": records, "diagnostics": diagnostics}
