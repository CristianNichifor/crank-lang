"""build.json: what a native build was made from, with, and into.

The file holds no time and no folder of this machine, so the same compiler, Clang,
sources and options write the same bytes anywhere.
"""
from dataclasses import asdict
import functools
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import subprocess

from crank_lang.backends.shared.build_files import TOOLS, digest_file, driver_trace, release_source_name, write_atomic

FORMAT = "crank.build-facts.v1"
BUILD_FACTS = "build.json"
# They name folders of this machine: the make rule for make, the link receipt of a program with C code in its commands.
_LOCAL_FILES = frozenset({"module.d", "module.native.json"})
_COMPILER_ROOT = Path(__file__).resolve().parents[3]


@functools.cache
def compiler_version():
    """git describe of the compiler's checkout; "unknown" for a copy without its history."""
    try:
        found = subprocess.run(["git", "-C", str(_COMPILER_ROOT), "describe", "--always", "--dirty", "--abbrev=12"],
                               capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return found.stdout.strip() if found.returncode == 0 and found.stdout.strip() else "unknown"


def compiler_sha256():
    """Fingerprint the compiler sources even in edited and history-free checkouts.

    Hash fresh bytes for each receipt. Sorting POSIX names keeps the order
    independent of directory traversal and the host's path separator.
    """
    sources = [_COMPILER_ROOT / "crank", _COMPILER_ROOT / "crank.py", *(_COMPILER_ROOT / "crank_lang").rglob("*.py")]
    digest = sha256()
    # The walk already produced the paths to read. Keep them alongside the
    # portable names and read each source from the original path.
    prefix = _COMPILER_ROOT.as_posix().rstrip("/") + "/"
    for name, path in sorted((path.as_posix().removeprefix(prefix), path) for path in sources):
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def host_triple():
    return f"{platform.machine().lower()}-{platform.system().lower()}"


def portable_command(command, output, *, published=None):
    """A command without this machine in it: the tool by its name, files from the output folder."""
    folders = (str(output),) if published is None or published == output else (str(output), str(published))
    words = [Path(command[0]).name]
    for word in command[1:]:
        # The number of backend jobs depends on the machine, not the output.
        if word.startswith(("-Wl,--thinlto-jobs=", "-Wl,/opt:lldltojobs=")): continue
        for folder in folders:
            word = word.replace(folder + os.sep, "").replace(folder, ".")
        # A staged build names the objects it reused by the folder they came from.
        if os.sep + ".native-cache" + os.sep in word: word = word[word.index(".native-cache" + os.sep):]
        if word.startswith("-fuse-ld=") and os.sep in word:
            word = "-fuse-ld=" + Path(word.split("=", 1)[1]).name
        words.append(word)
    return words


def native_facts(output, *, tool, compile_command, links, hardening, native_artifact, optimize, native_lto,
                 published=None):
    """The part of the facts that only the native build knows; build() adds inputs and outputs."""
    program_only = native_artifact == "exe"
    return {
        "clang": {"version": tool.get("version", ""), "target": tool.get("target", "")},
        "host": host_triple(),
        "target": tool.get("target", ""),
        "optimize": bool(optimize),
        "native_artifact": native_artifact,
        "native_lto": native_lto,
        "compile": portable_command(compile_command, output),
        "link": {Path(command[-1]).name: portable_command(command, output, published=published) for command in links},
        "hardening": {**asdict(hardening),
                      "compile_options": hardening.compile_options(program_only=program_only),
                      "link_options": {"library": hardening.link_options(program=False),
                                       "program": hardening.link_options(program=True)}},
    }


@functools.cache
def _clang_version_at(path, stamp, traced):
    """(first line of clang --version, the whole trace that begins with it for a build receipt or None)."""
    try:
        if traced:
            trace = driver_trace(path)
            return trace.partition("\n")[0], trace
        found = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return "", None
    return found.stdout.splitlines()[0] if found.returncode == 0 and found.stdout else "", None


def clang_version(compiler):
    """The first line of clang --version, asked once for one installed file."""
    path = Path(compiler).resolve()
    status = path.stat()
    version, trace = _clang_version_at(str(path), (status.st_mtime_ns, status.st_size), TOOLS[0] is not None)
    if trace is not None: TOOLS[0].traced(str(path), trace)
    return version


WASM_LD_STACK = "wasm-ld default"


def clang_wasm_facts(output, command, *, compiler, optimize):
    """The one Clang command that compiles and links module.wasm, and what it asks of wasm-ld."""
    words = portable_command(command, output)
    stack = next((word.rsplit("=", 1)[1] for word in words if word.startswith("-Wl,-z,stack-size=")), WASM_LD_STACK)
    return {"backend": "clang", "clang": {"version": clang_version(compiler), "target": "wasm32"},
            "optimize": bool(optimize), "command": words,
            "link_options": [word for word in words if word.startswith("-Wl,")], "stack_size": stack}


def wasm_only_facts(wasm):
    """The facts of a build that wrote no native file."""
    return {"host": host_triple(), "target": "wasm32", "wasm": wasm}


def source_inputs(sources, folder, collections):
    """input_digests under the names that a release trap report gives a file."""
    return input_digests(sources, functools.cache(lambda path: release_source_name(path, folder, collections)))


def input_digests(sources, name):
    """SHA-256 of every source module read, core: and base: included, under a name that holds no folder.

    sources maps a path to its text, or to None for a file to read now."""
    digests = {}
    for path, text in sources.items():
        digests[name(path)] = sha256(text.encode()).hexdigest() if text is not None else digest_file(path)
    return digests


def name_files(value, name):
    """Rename, in place, the "file" of every record of a dumped tree; name maps a path to its portable name."""
    # A dump is plain JSON data, so the exact types are tested: this walk runs on every build.
    pending = [value]
    pop, push = pending.pop, pending.append
    while pending:
        item = pop()
        if type(item) is dict:
            file = item.get("file")
            if file and isinstance(file, (str, os.PathLike)): item["file"] = name(os.fspath(file))
            # Declaration identities start with the file of the declaration.
            for key in _IDENTITY_KEYS:
                if key not in item: continue
                identity = item[key]
                while isinstance(identity, list) and identity and isinstance(identity[0], list): identity = identity[0]
                if isinstance(identity, list) and identity and isinstance(identity[0], str): identity[0] = name(identity[0])
            children = item.values()
        else:
            children = item
        for child in children:
            kind = type(child)
            if kind is dict or kind is list: push(child)


_IDENTITY_KEYS = ("source_declaration_id", "function_instance_id")


def write_build_facts(output, facts, inputs, artifacts, *, borrowed_dispatch=None, lock_sha256=None):
    """Write build.json into output and return its path; artifacts are the files the build wrote there."""
    record = {"format": FORMAT, "compiler": compiler_version(), "compiler_sha256": compiler_sha256(),
              "locked": lock_sha256 is not None, "lock_sha256": lock_sha256, **facts, "inputs": inputs,
              "outputs": {path.name: digest_file(path) for path in map(Path, artifacts)
                          if path.name not in _LOCAL_FILES and path.is_file()}}
    if borrowed_dispatch is not None:
        selections = borrowed_dispatch if isinstance(borrowed_dispatch, tuple) else (borrowed_dispatch,)
        entries = [{"trait": s.trait, "records": s.records} for s in selections]
        # Preserve the original single-trait build record.
        record["borrowed_dispatch"] = entries[0] if len(entries) == 1 else entries
    path = Path(output) / BUILD_FACTS
    write_atomic(path, json.dumps(record, indent=2, sort_keys=True) + "\n")
    return path


def _read_reproduction(artifacts):
    """Only open paths returned by the builder. Receipt names and commands are data."""
    files = {path.name: path for path in map(Path, artifacts) if path.name not in _LOCAL_FILES}
    try:
        raw = files.pop(BUILD_FACTS).read_bytes()
        record = json.loads(raw)
    except (KeyError, OSError, ValueError) as error:
        raise ValueError(f"E817: cannot read {BUILD_FACTS}: {error}") from error
    required = {"compiler", "compiler_sha256", "host", "target", "locked", "lock_sha256"}
    if (not isinstance(record, dict) or record.get("format") != FORMAT or not required <= record.keys()
            or not isinstance(record.get("inputs"), dict) or not record["inputs"]
            or not isinstance(record.get("outputs"), dict) or not record["outputs"]):
        raise ValueError(f"E817: invalid {BUILD_FACTS}")
    outputs = record["outputs"]
    for name in sorted(files.keys() | outputs.keys()):
        if name not in files or name not in outputs:
            raise ValueError(f"E817: {name} missing from build or {BUILD_FACTS}")
        try:
            actual = digest_file(files[name])
        except OSError as error:
            raise ValueError(f"E817: cannot read {name}: {error}") from error
        if actual != outputs[name]:
            raise ValueError(f"E817: {name} differs from its digest in {BUILD_FACTS}")
    return raw, record


def check_reproduction(first, second):
    """Compare two completed builds, including all recorded options and both file sets."""
    left_bytes, left = _read_reproduction(first)
    right_bytes, right = _read_reproduction(second)
    if left_bytes == right_bytes: return
    for field in ("outputs", "inputs"):
        a, b = left.get(field), right.get(field)
        if isinstance(a, dict) and isinstance(b, dict):
            for name in sorted(a.keys() | b.keys()):
                if a.get(name) != b.get(name):
                    raise ValueError(f"E817: {field} differ between builds: {name}")
    for key in sorted(left.keys() | right.keys()):
        if left.get(key) != right.get(key):
            raise ValueError(f"E817: {BUILD_FACTS} differs between builds: {key}")
    raise ValueError(f"E817: {BUILD_FACTS} differs between builds")
