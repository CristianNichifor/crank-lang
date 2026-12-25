"""Whether what crank build left in a folder is what the same command would write again.

Paths are noted as they were asked for, joined to the working folder but not normalised: "link/.." and the
folder above link are two places. What they lead to is noted beside them.

A build that succeeds leaves RECEIPT in its output folder: every input it read and every file it wrote.
The next build of the same command compares them, and when all are as they were it prints what that build
printed and stops. Anything it cannot tell is a build. The inputs:

- the options, the file that the source path leads to, the working folder, the output folder itself, the umask
  and the environment, except IGNORED_ENVIRONMENT
- Python, and every file of this compiler and its runtime
- the content of each source, crank.toml and crank.lock, and what is there for each name that was looked
  up, also when that was nothing (target_files.ASKED, as for crank check --watch)
- the C compiler, its linker, their libraries, the C headers and the folders where these are searched

Sources and outputs are read again. The compiler and the tools are hundreds of megabytes, so for them the file,
its size and its times must be the same. The change time of a file cannot be set, and a tool that changed after
the build began, or less than MARGIN before, gives no receipt. Clang is still asked how it would compile and
link, since a configuration file or another GCC changes that.

Two builds may write into one folder at once. A receipt is then left by neither: see Recorder.begin, and
build_files.without_receipt for a build with --cache off.
"""
from errno import ENOENT
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import shutil
from stat import S_IFMT, S_IMODE, S_ISDIR, S_ISREG
import subprocess
import sys
import time

from crank_lang.backends.shared import build_files

FORMAT = "crank.build-receipt.v2"
RECEIPT = build_files.RECEIPT
COMPILER = Path(__file__).resolve().parents[2]
# Seconds. Longer than any step of the clock that a file system takes its times from.
MARGIN = 2.0
# What a shell changes between two commands, and the size of its window. No tool of a build reads them.
IGNORED_ENVIRONMENT = frozenset({"_", "SHLVL", "OLDPWD", "COLUMNS", "LINES"})
# The programs that a build looks up on PATH.
SEARCHED = ("clang", "ld", "ld.lld", "wasm-ld", "llvm-ar", "ar")
# Files that a build removes when it does not write them.
OPTIONAL = ("build.json", "module.features.json", "module.no-trap.json", "module.profile.json", "module.memory.json")
# Removing it is how one asks for a clean native build.
OBJECTS = ".native-cache"
# Commands that read files which nobody lists here, or that do more than write files.
UNRECORDED = ("foreign_object", "foreign_header", "foreign_bitcode", "link_library", "check_items", "reproduce_check",
              "verify_ir", "reuse_direct", "wasm_memory_pages")


def supported(): return sys.platform == "linux"


def content(path):
    """What a build can see of a path that it asked for."""
    try: seen = os.stat(path)
    except ValueError: return None
    except OSError as error:
        # nearest_config refuses a crank.toml that leads nowhere and ignores one that is absent.
        return ["nowhere", os.readlink(path)] if os.path.islink(path) else None if error.errno == ENOENT else ["unreadable", str(path), error.errno]
    try:
        place = os.path.realpath(path)
        if S_ISDIR(seen.st_mode):
            # nearest_config refuses another spelling of crank.toml, which is asked for as a file.
            return ["folder", place, sorted(name for name in os.listdir(path) if name != "crank.toml" and name.lower() == "crank.toml")]
        if not S_ISREG(seen.st_mode): return ["other", place, S_IFMT(seen.st_mode)]
        with open(path, "rb") as stream: return ["file", place, sha256(stream.read()).hexdigest()]
    except OSError as error: return ["unreadable", str(path), error.errno]


def stamp(path):
    """The file behind a path without reading it; None when there is none."""
    try: seen = os.stat(path)
    except (OSError, ValueError): return None
    return [seen.st_dev, seen.st_ino, seen.st_mode, seen.st_size, seen.st_mtime_ns, seen.st_ctime_ns]


def compiler_state():
    """(digest of the stamps of all files of this compiler and its runtime, the latest change of one)."""
    held = []
    pending = [COMPILER / "crank_lang", COMPILER / "runtime"]
    while pending:
        with os.scandir(pending.pop()) as found:
            for entry in found:
                if entry.is_dir():
                    if entry.name != "__pycache__": pending.append(entry.path)
                else: held.append((entry.path, stamp(entry.path)))
    held += [(str(path), stamp(path)) for path in (COMPILER / "crank", COMPILER / "crank.py")]
    held.sort()
    latest = max(seen[-1] for _, seen in held if seen is not None)
    return sha256(repr(held).encode()).hexdigest(), latest


def read(path):
    """The receipt in a file, or None for one that is damaged or belongs to a build that runs."""
    with open(path, "rb") as stream: digest, _, body = stream.read().partition(b"\n")
    return json.loads(body) if sha256(body).hexdigest().encode() == digest else None


def write(path, receipt):
    body = json.dumps(receipt, separators=(",", ":"))
    build_files.write_atomic(path, sha256(body.encode()).hexdigest() + "\n" + body)


def request(options, entry, folder):
    """The digest of what was asked, of whom and where, or None for a command without receipts.

    entry is the file that the source path leads to: the compiler looks beside that one for modules."""
    if any(options[name] for name in UNRECORDED) or options["target_cpu"] == "native": return None
    if options["release"] and options["unlocked"]: return None  # it warns
    options = {name: value for name, value in options.items() if name != "compiler_jobs"}
    environment = {name: value for name, value in os.environ.items() if name not in IGNORED_ENVIRONMENT}
    at = os.stat(folder)
    asked = [FORMAT, options, entry, build_files.umask(), os.getcwd(), str(Path(folder).resolve()), at.st_dev, at.st_ino, environment, sys.version, sys.executable]
    return sha256(json.dumps(asked, sort_keys=True, default=os.fspath).encode("utf-8", "surrogateescape")).hexdigest()


def searched():
    """{name: [what PATH gives, the file behind it]} for the programs of a build."""
    found = {name: shutil.which(name) for name in SEARCHED}
    return {name: path and [path, os.path.realpath(path)] for name, path in found.items()}


def outputs_of(paths):
    """{path: (digest, mode)}, or None when one is not a plain file."""
    found = {}
    for path in map(str, paths):
        seen = os.lstat(path)
        if not S_ISREG(seen.st_mode): return None
        found[path] = [build_files.digest_file(path), S_IMODE(seen.st_mode)]
    return found


def _named(trace):
    """The absolute paths in the commands of clang -###, also behind -L or an equals sign."""
    return set(re.findall(r'"(?:-[A-Z]|[^"/]*=)?(/[^"]+)"', trace))


def _libraries(tools, loader):
    """The shared libraries that programs load, with the files that decide which; None when that is unknown."""
    found = set()
    for tool in sorted({os.path.realpath(tool) for tool in tools}):
        with open(tool, "rb") as stream:
            if stream.read(4) != b"\x7fELF": continue
        # What ldd does, without its shell script. It does not run the tool.
        done = subprocess.run([loader, "--list", tool], capture_output=True, text=True, timeout=60)
        listed = re.findall(r"(?:=> |^\s*)(/\S.*) \(0x[0-9a-f]+\)$", done.stdout, re.MULTILINE)
        if done.returncode or "not found" in done.stdout or not listed: return None
        found.update(listed)
    if not found: return None
    searched = {folder for folder in os.environ.get("LD_LIBRARY_PATH", "").split(":") if folder}
    return found | searched | {loader, "/etc/ld.so.cache", "/etc/ld.so.preload"}


def _link_inputs(words):
    """The files that the linker is told to read by the command of a -### trace."""
    if any(word.startswith("@") for word in words): return None  # a file with more options
    folders = [word[2:] for word in words if word.startswith("-L")]
    found, pending = set(folders), list(words)
    while pending:
        word = pending.pop()
        library = re.fullmatch(r"-l:?(.+)", word)
        if library:
            names = [library[1]] if word.startswith("-l:") else [f"lib{library[1]}.so", f"lib{library[1]}.a"]
            paths = [f"{folder}/{name}" for folder in folders for name in names]
        else:
            # Also behind an option: --dynamic-list=FILE. A name without a folder is searched for in a script.
            word = word.partition("=")[2] or word
            if word.startswith("-"): continue
            paths = [word] if word.startswith("/") else [os.path.abspath(word), *(f"{folder}/{word}" for folder in folders)]
        for path in paths:
            if path in found or not os.path.exists(path): continue
            found.add(path)
            # A small file can be a linker script, which names more files.
            if not os.path.isfile(path) or os.path.getsize(path) >= 65536: continue
            with open(path, "rb") as stream: script = stream.read()
            if script.startswith((b"\x7fELF", b"!<arch>")): continue
            pending += re.findall(r"[^\s(),;{}\"]+", re.sub(r"/\*.*?\*/", "", script.decode(errors="replace"), flags=re.DOTALL))
    return found


def _include_folders(trace):
    """Where the C compiler searches for headers, or None when one of the folders is relative to its own."""
    listed = [folder for name in ("CPATH", "C_INCLUDE_PATH") if os.environ.get(name) for folder in os.environ[name].split(":")]
    if not all(map(os.path.isabs, listed)) or re.search(r'"-(?:I|iquote|isystem|idirafter)"? ?"?[^/" ]', trace): return None
    return {path.rstrip("/") for path in {*_named(trace), *listed}}


def _tested(headers, order):
    """The paths that __has_include tests, so that a header which appears is noticed, or None when a name is unknown."""
    found = set()
    for header in headers:
        with open(header, "rb") as stream: text = stream.read()
        if b"__has_" not in text: continue
        text = text.replace(b"\\\r\n", b"").replace(b"\\\n", b"").decode(errors="surrogateescape")
        if re.search(r"__has_embed\s*\(", text): return None
        for operand in re.findall(r"__has_include(?:_next)?\s*\(\s*([^)]*)", text):
            name = re.fullmatch(r'<([^>]+)>\s*|"([^"]+)"\s*', operand)
            if name is None: return None  # a macro, or a macro of its own for __has_include
            name = name[1] or name[2]
            # An absolute name stays what it is. The folder of the header is searched first for a quoted one.
            found.update(os.path.join(folder, name) for folder in {*order, os.path.dirname(header)})
        # Without its parentheses it may only be asked about: another name for it would hide what is tested.
        if re.search(r"#\s*define\b.*__has_include", text): return None
    return found


def _searched(headers, order):
    """The folders in which a new file would be read in place of one of headers."""
    folders, below = set(order), set()
    for header in headers:
        folder = os.path.dirname(header)
        folders.add(folder)
        for root in order:
            if folder.startswith(root + "/"): below.add(folder[len(root) + 1:])
    for part in below:
        steps = part.split("/")
        folders.update(f"{root}/{'/'.join(steps[:count])}" for root in order for count in range(1, len(steps) + 1))
    return folders


class Tools:
    """What the C backend used, told by build_files.TOOLS."""

    def __init__(self):
        self.compiler = self.trace = None
        # A Wasm module may include nothing, so that the scan happened is noted too.
        self.headers, self.programs, self.scanned, self.complete = set(), set(), False, True
        self.linked = set()
        self.anew = False  # whether no object of an earlier build may be used

    def traced(self, compiler, trace): self.compiler, self.trace = compiler, trace

    def read(self, paths):
        """Headers of a compiled unit; what the build wrote itself has a name without a folder."""
        self.scanned = True
        for path in paths:
            if os.path.isabs(path): self.headers.add(path)
            elif os.path.dirname(path): self.complete = False

    def ran(self, program): self.programs.add(program)

    def link(self, inputs):
        """What a link read (native_build.LinkInputs), or None when that is unknown."""
        if inputs is None: self.complete = False
        else: self.linked.update(inputs["files"])

    def state(self):
        """{path: stamp} of everything the tools read, or None when that is not known."""
        if not self.complete or self.trace is None or not self.scanned: return None
        compile_only, link = build_files.split_trace(self.trace)
        named = _named(compile_only)
        words = shlex.split(link)
        linker, loader = words[0], words[words.index("-dynamic-linker") + 1]
        generators = {shlex.split(line)[0] for line in compile_only.splitlines() if line.startswith(' "')}
        beside = {os.path.dirname(path) for path in generators}
        def chosen(name):
            """Clang prefers a linker beside it to the one on PATH."""
            return next((path for folder in beside if os.path.isfile(path := os.path.join(folder, name))), None) or shutil.which(name) or name
        programs = {self.compiler, linker, *generators, *map(chosen, self.programs)}
        libraries = _libraries(programs, loader)
        inputs = _link_inputs(words)
        order = _include_folders(compile_only)
        tested = None if order is None else _tested(self.headers, order)
        if libraries is None or inputs is None or tested is None: return None
        paths = self.linked | tested | named | beside | programs | libraries | self.headers | inputs | _searched(self.headers, order)
        return {path: stamp(path) for path in sorted(paths)}


def recorder_for(args, folders, mode):
    """The Recorder of one crank build, or None where no receipts are kept and the build is an ordinary one.

    mode is on or verify: a build with --cache off does not import this module."""
    from crank_lang.tooling.compiler_profile import active
    if not supported(): return None
    try: os.getcwd()
    except OSError: return None  # it was removed; a receipt names it
    recorder = Recorder(args, folders, "off" if active() else mode)  # a profile is one of a whole build
    folders.push(recorder.ended)
    # Without a name, the entry file is looked up.
    if args.file is None and recorder.mode != "off": recorder.watch()
    return recorder


class Recorder:
    """One crank build: repeat() before it, then begin() and finish() around what writes files."""

    def __init__(self, args, folders, mode):
        self.args, self.options, self.folders, self.mode = args, dict(vars(args)), folders, mode
        self.started = time.time() - MARGIN
        self.asked, self.said, self.tools = {}, [], Tools()
        self.tools.anew = mode == "verify"
        self.place = self.entry = self.programs = None
        self.token = self.compiler = self.held = self.claimed = self.folder = None
        self.alone, self.cleaned, self.made = False, False, []

    def own_folder(self):
        """The folder of a build without -o, which this process then holds alone."""
        if self.folder is None:
            from crank_lang.tooling.run_folders import build_folder
            self.folder = self.folders.enter_context(build_folder(self.args.file))
        return self.folder

    def repeat(self):
        """Print what the last build printed, if its output is what this one would write."""
        if self.mode == "off": return False
        self.entry = os.path.realpath(self.args.file)
        receipt = self._current()
        if receipt is not None and self.mode == "on":
            for line in receipt["said"]: print(line, file=sys.stderr)
            for path in receipt["printed"]: print(path)
            return True
        self.claimed = receipt
        self.watch()
        return False

    def _current(self):
        try:
            output = self.args.output
            if output is None:
                from crank_lang.tooling.run_folders import build_path
                if not (build_path(self.args.file) / RECEIPT).is_file(): return None
                output = self.own_folder()
            self.place = Path(output).absolute() / RECEIPT
            receipt = read(self.place)
            return receipt if receipt is not None and self._holds(receipt, Path(output)) else None
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, subprocess.SubprocessError): return None

    def _holds(self, receipt, output):
        """Whether nothing differs from what receipt says: the cheap questions first."""
        if receipt["request"] != request(self.options, self.entry, output): return False
        if any(content(path) != seen for path, seen in receipt["asked"].items()): return False
        if any(stamp(path) != seen for path, seen in receipt["tools"].items()): return False
        if receipt["programs"] is not None and searched() != receipt["programs"]: return False
        if any(os.path.lexists(output / name) for name in receipt["absent"]): return False
        if receipt["objects"] and not (output / OBJECTS / "build.json").is_file(): return False
        if self.compiler is None: self.compiler = compiler_state()
        if receipt["compiler"] != self.compiler[0]: return False
        if outputs_of(receipt["outputs"]) != receipt["outputs"]: return False
        if receipt["trace"] is not None:
            compiler, trace = receipt["trace"]
            if build_files.driver_trace(compiler) != trace: return False
        if receipt["version"] is not None:
            from crank_lang.backends.c.build_facts import compiler_version
            if compiler_version() != receipt["version"]: return False
        return True

    def watch(self):
        """Note from here on what the build asks for, until close()."""
        from crank_lang.frontend import target_files
        target_files.ASKED[0] = self._note
        build_files.TOOLS[0] = self.tools
        self.working_folder, self.programs = os.getcwd(), searched()
        if self.compiler is None: self.compiler = compiler_state()

    def ended(self, kind, error, trace):
        """The end of the command, as the exit of a with statement."""
        self.close()
        if self.claimed is None or kind is not None and not issubclass(kind, Exception) or kind is RecursionError: return
        # finish() was not reached: the command that was taken for done now fails.
        self.place.unlink(missing_ok=True)
        print("error: the last build was taken for current, but a new one fails; please report this", file=sys.stderr)

    def close(self):
        target_files = sys.modules.get("crank_lang.frontend.target_files")
        if target_files is not None and target_files.ASKED[0] == self._note: target_files.ASKED[0] = None
        if build_files.TOOLS[0] is self.tools: build_files.TOOLS[0] = None
        self._leave()

    def _note(self, path):
        # Never os.path.abspath: it drops "link/.." without a look at where the link leads.
        path = os.path.join(self.working_folder, path)
        if path not in self.asked: self.asked[path] = content(path)

    def begin(self, output):
        """Take back the receipt of output, before anything there changes."""
        self.token, self.receipt = os.urandom(16).hex(), Path(output) / RECEIPT
        if self.folder is None: self._begin_shared(Path(output))
        else:
            build_files.write_atomic(self.receipt, self.token)
            self.alone = True
            self._forget_objects(Path(output))
        if self.mode == "verify" and not self.cleaned:
            self.claimed = None
            raise ValueError("--cache verify needs an output folder that it can write and that no other build uses")

    def _forget_objects(self, output):
        """For --cache verify: an object of the last build would only confirm itself. Nobody else is here."""
        if self.mode != "verify": return
        if (output / OBJECTS).is_symlink(): (output / OBJECTS).unlink()
        elif (output / OBJECTS).exists(): shutil.rmtree(output / OBJECTS)
        self.cleaned = True

    def _begin_shared(self, output):
        """begin for a folder that the user named, which other builds may use at the same time.

        Each build holds a shared lock on the folder until it ends and leaves its token in the receipt. One
        that finds nobody else here is alone, and stays so for as long as its token does: another build
        writes its own. So a receipt is only left by a build that no other one overlapped, even when that one
        was killed."""
        import fcntl
        try:
            missing = output
            while not missing.exists(): self.made.append(missing); missing = missing.parent
            output.mkdir(parents=True, exist_ok=True)
            self.held = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(self.held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.alone = True
            except BlockingIOError: pass
            build_files.write_atomic(self.receipt, self.token)
            if self.alone: self._forget_objects(output)
            # Another build can come between the two locks, and take itself for alone.
            fcntl.flock(self.held, fcntl.LOCK_SH)
            if self.receipt.read_text() != self.token:
                self.alone = False
                build_files.write_atomic(self.receipt, self.token)
        except (OSError, ValueError):
            # The build itself reports a folder that it cannot write.
            self.alone = False
            try: self.receipt.unlink(missing_ok=True)
            except OSError: pass

    def _leave(self):
        """Leave no token behind, and no folder that a refused build made."""
        if self.token is not None:
            try:
                if self.receipt.read_text() == self.token: self.receipt.unlink()
                for folder in self.made: folder.rmdir()
            except (OSError, ValueError): pass
        if self.held is not None: os.close(self.held)
        self.token = self.held = None

    def finish(self, output, artifacts, sources, *, tools, facts):
        """Leave the receipt of a build that succeeded, unless one of its inputs is uncertain.

        sources maps the path of each module to the text that was compiled."""
        if self.mode == "off": return
        if self.claimed is not None:
            claimed, self.claimed, made = self.claimed, None, outputs_of(artifacts) or {}
            wrong = [path for path in sorted(made.keys() | claimed["outputs"].keys()) if made.get(path) != claimed["outputs"].get(path)]
            if self.said != claimed["said"]: wrong.append("the warnings")
            if [str(path) for path in artifacts] != claimed["printed"]: wrong.append("the list of files")
            if wrong: raise ValueError("the last build was taken for current, but a new one differs; please report this:\n" + "\n".join(wrong))
        try: self._finish(Path(output), artifacts, sources, tools, facts)
        except (OSError, ValueError, IndexError, AttributeError, subprocess.SubprocessError): pass

    def _finish(self, output, artifacts, sources, tools, facts):
        # The source path may have led elsewhere while the program was compiled.
        if os.path.realpath(self.args.file) != self.entry or self.entry not in sources: return
        key, limit = request(self.options, self.entry, output), int(self.started * 1e9)
        if not self.alone or key is None or self.compiler[1] >= limit or not self._compiled(sources): return
        if tools and (searched() != self.programs or self.programs["clang"] is None
                      or os.path.realpath(self.tools.compiler or "") != self.programs["clang"][1]): return
        used = self.tools.state() if tools else {}
        if used is None or any(seen is not None and seen[-1] >= limit for seen in used.values()): return
        version = None
        if facts:
            from crank_lang.backends.c.build_facts import compiler_version
            version = compiler_version()
        if self.held is not None:
            import fcntl
            fcntl.flock(self.held, fcntl.LOCK_EX | fcntl.LOCK_NB)  # an OSError while another build is here
        if self.receipt.read_text() != self.token: return
        written = outputs_of(artifacts)
        if written is None: return
        write(self.receipt, {
            "request": key, "asked": self.asked, "compiler": self.compiler[0], "tools": used,
            "programs": self.programs if tools else None,
            "trace": [self.tools.compiler, self.tools.trace] if tools else None, "version": version,
            "outputs": written, "absent": [name for name in OPTIONAL if not os.path.lexists(output / name)],
            "objects": (output / OBJECTS / "build.json").is_file(), "printed": [str(path) for path in artifacts], "said": self.said})

    def _compiled(self, sources):
        """Whether the noted files hold the text that was compiled: one may have changed between the two reads."""
        read = {seen[1]: (path, seen[2]) for path, seen in self.asked.items() if seen is not None and seen[0] == "file"}
        for path, text in sources.items():
            place, digest = read.get(os.path.realpath(path), (None, None))
            if place is None: return False
            if sha256(text.encode()).hexdigest() == digest: continue
            # Python reads every kind of line end as one.
            with open(place, "rb") as stream: raw = stream.read()
            if sha256(raw).hexdigest() != digest: return False
            if raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n") != text.encode(): return False
        return True
