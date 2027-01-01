"""Content-addressed, separately compiled native translation units.

The emitter supplies structured module bodies and a common ABI/runtime header.
Only objects with a matching receipt and digest may be reused. Cache entries are
published after successful compilation; linking remains the caller's job.

CRANK_NATIVE_OBJECT_CACHE=/absolute/folder also shares objects between output
folders of one user on one machine (SharedObjectCache). It is off when unset or
empty. The folder is trusted: digests find damage, not a deliberate forgery.
"""
from crank_lang.backends.c.compiler_process import run, stop_all, worker
from crank_lang.support.compiler_profile import phase
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
import functools
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import stat
from subprocess import CalledProcessError, SubprocessError, TimeoutExpired
from tempfile import NamedTemporaryFile
import threading
import time
from crank_lang.backends.shared.build_files import TOOLS, digest_file, driver_trace, split_trace, write_atomic


FORMAT = "unified.native-objects.v1"
# The folder that debug info resolves file names against, in place of the working folder.
DEBUG_FOLDER = "-fdebug-compilation-dir=."
TOOL_ENV = ("PATH", "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "OBJC_INCLUDE_PATH",
            "COMPILER_PATH", "GCC_EXEC_PREFIX", "SDKROOT", "MACOSX_DEPLOYMENT_TARGET",
            "SOURCE_DATE_EPOCH")


@dataclass(frozen=True)
class Hardening:
    """Exploit mitigations of a hosted native build, the same in debug and release.

    Each is passed explicitly, so a build does not depend on what the installed
    compiler happens to default to. A freestanding object takes none of them: it
    has no libc to supply __stack_chk_fail and is linked by its own kernel or loader.
    """
    stack_protector: bool = True         # canary in every function with an array or an address-taken local
    position_independent: bool = True    # programs load at a random address (ET_DYN)
    read_only_relocations: bool = True   # relocations resolved at load, then the GOT is read-only
    non_executable_stack: bool = True
    branch_protection: bool = True       # aarch64 only: return-address signing and landing pads

    def compile_options(self, *, program_only, target=None):
        """Options of every object. Only a build that links no library may use -fPIE:
        module.so links the same objects, and those must be -fPIC. COFF code takes
        neither: a PE image is relocatable as it is."""
        target = target or host_target()
        options = ["-fstack-protector-strong"] if self.stack_protector else ["-fno-stack-protector"]
        if target != COFF:
            options.append("-fPIE" if self.position_independent and program_only else "-fPIC")
        if self.branch_protection and platform.machine().lower() in {"aarch64", "arm64"} and target == ELF:
            options.append("-mbranch-protection=standard")
        return options

    def link_options(self, *, program, target=None):
        """Options of one link; the -z options belong to ELF linkers. lld-link marks
        every image for ASLR and a non-executable stack unless told not to."""
        target = target or host_target()
        if target == COFF:
            return [*([] if self.position_independent else ["-Wl,/dynamicbase:no"]),
                    *([] if self.non_executable_stack else ["-Wl,/nxcompat:no"])]
        if target != ELF:
            return []
        options = ["-pie" if self.position_independent else "-no-pie"] if program else []
        if self.read_only_relocations: options.append("-Wl,-z,relro,-z,now")
        if self.non_executable_stack: options.append("-Wl,-z,noexecstack")
        return options


@dataclass(frozen=True)
class NativeTarget:
    """The object format of a native build and the options that follow from it.

    Clang's default target is the host's, so the host decides: ELF on Linux and
    the BSDs, Mach-O on macOS, COFF on Windows, where the LLVM build targets MSVC.
    That Clang rejects -fPIC and -fPIE, would link with link.exe, has no libm
    (the C library holds the math functions) and runs only a program named .exe.
    """
    format: str  # "elf", "macho" or "coff"

    @property
    def program_name(self):
        return "program.exe" if self.format == "coff" else "program"

    @property
    def system_linker(self):
        """The linker a link runs, part of the key of a reused link."""
        return "lld-link" if self.format == "coff" else "ld"

    def link_options(self):
        """Keep the link time and temporary directory out of PE image metadata."""
        # lld-link expands %_PDB% to the basename. A staged link's absolute
        # PDB path stops existing when the image and symbols are published.
        return ["-fuse-ld=lld", "-Wl,/timestamp:0", "-Wl,/pdbaltpath:%_PDB%"] if self.format == "coff" else []

    def library_options(self, libraries):
        """Pass the recorded SDK stub directly, preserving input order and repeats."""
        return [item["path"] if item.get("exact") or self.format == "macho" and item["path"].endswith(".tbd")
                else f"-l{item['name']}" for item in libraries]

    def math_library(self, *, standalone=False):
        if self.format == "coff": return []
        if standalone and self.format == "elf" and platform.system() == "Linux":
            # Have the linker decide from the finished objects. Even generated
            # code without an explicit math call can require a libm symbol.
            # Restore the driver's policy before its own libraries follow.
            return ["-Wl,--push-state,--as-needed", "-lm", "-Wl,--pop-state"]
        return ["-lm"]

    def random_library(self):
        return ["-lbcrypt"] if self.format == "coff" else []

    def thread_options(self, threads):
        """The Windows task pool uses Win32 calls, so its driver needs no -pthread."""
        options = [f"-DUNI_THREADS={threads}"]
        if self.format != "coff": options.append("-pthread")
        return options


ELF, MACHO, COFF = NativeTarget("elf"), NativeTarget("macho"), NativeTarget("coff")


def host_target():
    return {"Darwin": MACHO, "Windows": COFF}.get(platform.system(), ELF)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def content_key(value):
    return sha256(_canonical(value)).hexdigest()


def _unit_keys(base, include=""):
    """Hash the canonical base, name and source without joining the C text.

    A module's source is include + body. JSON escapes each character
    independently, so the two encoded strings can share one pair of
    quotes. A cache hit never needs the combined translation unit.
    """
    prefix = sha256(_canonical({"base": base})[:-1])
    prefix.update(b',"name":')
    source = b',"source":'
    included = source + _canonical(include)[:-1]

    def key(name, body, prepend=False):
        digest = prefix.copy()
        # A standalone string needs no sorting or object separators.
        digest.update(json.dumps(name).encode())
        digest.update(included if prepend else source)
        encoded = json.dumps(body).encode()
        digest.update(memoryview(encoded)[1:] if prepend else encoded)
        digest.update(b"}")
        return digest.hexdigest()

    return key


def tool_identity(compiler):
    executable = Path(compiler).resolve()
    if os.sep in str(compiler): compiler = str(Path(compiler).absolute())
    # One driver trace contains version, target and configuration defaults;
    # avoid two redundant process launches for --version and -dumpmachine.
    # The trace names its working folder, so it runs in one that is always the same.
    driver = linking = None
    if platform.system() == "Linux":
        # The same process also says how it would link: LinkInputs needs that, build_objects takes it out.
        try:
            trace = driver_trace(compiler)
            driver, linking = split_trace(trace)
            if TOOLS[0] is not None: TOOLS[0].traced(compiler, trace)
        except CalledProcessError: pass  # it can compile but not link
    if driver is None:
        driver = run([compiler, "-###", "-x", "c", "-c", "-"], input="", check=True,
                     capture_output=True, text=True, timeout=60, cwd=os.sep).stderr
    return {
        "linking": linking,
        "path": str(executable), "binary": digest_file(executable),
        "version": driver.splitlines()[0] if driver else "",
        "target": next((line.removeprefix("Target: ") for line in driver.splitlines()
                        if line.startswith("Target: ")), ""),
        # Clang's driver trace includes default configuration files/options,
        # target ABI, CPU and resource/include search directories.
        "driver": driver,
        "environment": {name: os.environ.get(name) for name in TOOL_ENV},
    }


class _ToolDigests(dict):
    """The executable and shared library links can request the same linker concurrently."""

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()


def tool_digest(path, seen=None):
    """digest_file of a tool binary, which one build reads at most once.

    seen has the digests that this build has taken, by resolved path. build_objects starts it anew
    for every build, so nothing passes from one build to the next: a tool that was replaced under
    the stamp of the old one is read in full by the next build. Without seen each call reads the file.
    """
    path = str(path)
    if seen is None: return digest_file(path)
    # Only the two link workers share this lock. Leave failed reads out of
    # the table so the next caller still tries the file for itself.
    with seen.lock if isinstance(seen, _ToolDigests) else nullcontext():
        digest = seen.get(path)
        if digest is None:
            digest = seen[path] = digest_file(path)
        return digest


def rule_prerequisites(rule, inputs):
    """The files of the one make rule that cc -M writes for inputs, with its quoting undone.

    A compiler writes a space as "\\ " after doubling the backslashes before it, # as "\\#"
    and $ as "$$"; every other character, quotes included, stands for itself. Clang also
    turns a backslash of a name into a slash, so an input takes its own spelling back.
    """
    given = {path.replace("\\", "/"): path for path in inputs}
    body = rule.split(":", 1)[1]
    # Most driver rules use backslashes only to continue a line. Avoid
    # matching and unquoting each byte of every system header in that case.
    simple = body.replace("\\\n", " ")
    if "\\" not in simple and "$$" not in simple:
        return sorted({given.get(name, name) for name in simple.split()})
    words = re.findall(r"(?:\\[ #]|\$\$|\\(?!\n)|[^\s\\])+", body)
    def plain(word):
        word = re.sub(r"(\\*)\\ ", lambda m: m[1][:len(m[1]) // 2] + " ", word)
        return word.replace("\\#", "#").replace("$$", "$")
    return sorted({given.get(name, name) for name in map(plain, words)})


def _dependency_scan(command, header):
    # Resolve includes on every build, including newly shadowed system headers.
    # The generated bodies contain no includes; this is the complete dependency
    # closure for every unit. -M includes system headers, unlike -MM/-MMD.
    # The scan runs where the units compile, so both resolve a relative folder alike.
    result = run([*command, "-x", "c", "-M", "-MT", "native", header.name],
                 check=True, capture_output=True, text=True, timeout=60, cwd=header.parent)
    return result.stdout


def _header_digests(folder, paths):
    # Re-read even same-stamp headers. A single scratch buffer serves all
    # the small files and bounds memory for arbitrarily large ones.
    buffer = memoryview(bytearray(64 * 1024))
    dependencies = []
    for path in paths:
        digest = sha256()
        location = path if os.name == "posix" and path.startswith("/") else folder / path
        with open(location, "rb", buffering=0) as stream:
            while (count := stream.readinto(buffer)) != 0:
                if count is None: raise BlockingIOError(f"Could not read header: {path}")
                digest.update(buffer[:count])
        dependencies.append((path, digest.hexdigest()))
    return dependencies


def dependency_identity(command, header):
    rule = _dependency_scan(command, header)
    return _header_digests(header.parent, rule_prerequisites(rule, [header.name]))


def is_script(program):
    """Whether a tool is no program of this Linux system but a script, which may read anything."""
    if platform.system() != "Linux": return False
    with open(program, "rb") as stream: return stream.read(4) != b"\x7fELF"


def _trace_words(line):
    """Split ordinary Clang -### rows in bulk, preserving POSIX shlex semantics.

    Fast rows are entirely double quoted with single spaces between
    arguments. Escapes, adjacent strings and every other form still go
    through shlex, including its diagnostics for malformed traces.
    """
    if "\\" not in line:
        parts = line.strip(" \t").split('"')
        if (len(parts) >= 3 and len(parts) % 2 and not parts[0] and not parts[-1]
                and all(gap == " " for gap in parts[2:-1:2])):
            return parts[1::2]
    return shlex.split(line)


def staged_elf_linker(command, compiler, driver, linking):
    """The traced linker only for ordinary Clang links with relocatable input paths.

    The trace describes Clang compiling stdin. A wrapper, config file or
    linker script can choose different inputs based on the temporary
    directory or the kind of image being linked. In doubt, run the real link.
    """
    if not driver or not linking or "Configuration file:" in driver: return None
    if "clang version" not in driver.partition("\n")[0]: return None
    if any(name.startswith(("CCC_", "CLANG_")) or name in {"LD_PRELOAD", "LD_AUDIT"}
           for name in os.environ): return None
    if not linking.lstrip().startswith('"') or "\n" in linking: return None
    try:
        jobs = [_trace_words(line) for line in driver.splitlines() if line.lstrip().startswith('"')]
        if len(jobs) != 1 or jobs[0][1:2] != ["-cc1"] or "-emit-obj" not in jobs[0]: return None
        if jobs[0][-5:] != ["-o", "unit.o", "-x", "c", "-"]: return None
        if Path(jobs[0][0]).resolve(strict=True) != compiler or is_script(compiler): return None
        words = _trace_words(linking)
        if words.count("unit.o") != 1 or words[words.index("-o") + 1] != "a.out": return None
        selected = Path(words[0])
        if not selected.is_absolute() or selected.name not in {"ld", "ld.bfd", "ld.lld", "ld.gold"}: return None
        # Reject script selection both in the probe and in the actual driver
        # arguments, including -Wl,-T,... and -Xlinker --script=... .
        if any(word.startswith(("-B", "-fuse-ld", "--ld-path", "--config", "-Xlinker"))
               for word in command): return None
        for word in (*words, *command):
            args = word[4:].split(",") if word.startswith("-Wl,") else [word]
            if any(arg.startswith(("@", "-T", "-dT", "-script", "--script", "-default-script",
                                   "--default-script", "-version-script", "--version-script")) for arg in args):
                return None
        linker = selected.resolve(strict=True)
        return None if is_script(linker) else linker
    except (OSError, ValueError, IndexError, RuntimeError):
        return None


# What the linker reads and Clang does not turn into an option.
LINK_ENV = ("LD_LIBRARY_PATH", "LD_RUN_PATH", "LDEMULATION", "GNUTARGET", "LIBRARY_PATH")
# Where ld looks after the folders that Clang names.
LINK_FOLDERS = ("/etc/ld.so.conf", "/etc/ld.so.conf.d") + tuple(folder + part for folder in ("/usr/local/lib", "/lib", "/usr/lib") for part in ("", "64", f"/{platform.machine()}-linux-gnu"))
# Seconds. A file system takes its times from a clock with steps, so a newer file can look unchanged.
LINK_MARGIN = 2.0


class LinkInputs:
    """The files that one ELF link read, which the names of its objects do not tell: libraries, startup
    files and linker scripts, also those that a compiler wrapper or a configuration file adds.

    The linker lists them in a dependency file. The folders where it searched are kept as well, since a new
    library in one can come first. Libraries are megabytes and every build asks, so a file is compared
    by its identity, size and times, not by its bytes.
    """

    def __init__(self, linking, rule):
        self.linking, self.rule = _trace_words(linking), rule
        self.started = time.time() - LINK_MARGIN
        # A linker does not list a file with options.
        self.known = not any(word.startswith("@") for word in self.linking)

    def options(self):
        # Not -Wl, which splits at a comma in the path.
        return ["-Xlinker", f"--dependency-file={self.rule}"]

    def read(self, command):
        """{"files": {path: state}, "folder": where relative names start or None} after the link, or None if unknown."""
        try: rule = self.rule.read_text()
        except (OSError, UnicodeDecodeError): return None
        finally: self.rule.unlink(missing_ok=True)
        # One file on each line up to the first empty one. ld quotes nothing; lld quotes as Make wants it.
        names = [line.removesuffix("\\").strip() for line in rule.partition("\n\n")[0].splitlines()[1:]]
        paths = {name if os.path.exists(name) else name.replace("\\ ", " ").replace("\\#", "#").replace("$$", "$") for name in names}
        paths -= set(command)  # the objects, which are named by their content
        folders = {word[2:] for word in self.linking if word.startswith("-L")} | {os.path.dirname(path) or "." for path in paths}
        # Lists of folders where a library that another one needs is searched for: options and the environment.
        lists = [word.rpartition("=")[2] for word in self.linking] + [os.environ.get(name, "") for name in LINK_ENV]
        tools = {part for words in lists for part in words.split(":") if os.path.isabs(part) and os.path.exists(part)}
        if not self.known or not names or not all(map(os.path.exists, paths)): return None
        paths |= folders | tools
        # The working folder may be gone, and is only asked for when a name starts there. Joined, not
        # normalised: "link/.." is not the folder that holds link.
        folder = None if all(map(os.path.isabs, paths)) else os.getcwd()
        files = {os.path.join(folder or os.sep, path): self.state(path) for path in sorted(paths | set(LINK_FOLDERS))}
        if any(state is not None and state[-1] >= self.started * 1e9 for state in files.values()): return None
        return {"files": files, "folder": folder}

    @staticmethod
    def state(path):
        try: seen = os.stat(path)
        except OSError: return None
        return [seen.st_dev, seen.st_ino, seen.st_size, seen.st_mtime_ns, seen.st_ctime_ns]

    @classmethod
    def unchanged(cls, inputs):
        return ((inputs["folder"] is None or inputs["folder"] == os.getcwd())
                and isinstance(inputs["files"], dict) and bool(inputs["files"])
                and all(cls.state(path) == state for path, state in inputs["files"].items()))


def cached_object_valid(object_path, receipt_path, key, name=None, known=None, folder=None, *, receipts=None):
    """Whether an object is the one that its receipt describes.

    Save a validated receipt for the link and build record when requested.
    known has the digests of the headers that this build has read, which are not read again. An absolute
    path is always looked up. A relative one starts at the folder of the object, so it is looked up only when
    folder, where the scan of this build resolved its relative names, is that same folder: a staged build
    scans in another folder, where the same name is another file, and reads the file of the object."""
    # Compared as written: two spellings of one folder only cost the read that this saves.
    here = bool(known) and folder is not None and str(Path(object_path).parent) == str(Path(folder))

    def included(path):
        return known and (here or os.path.isabs(path)) and known.get(path) or digest_file(object_path.parent / path)
    try:
        receipt = json.loads(receipt_path.read_text())
        valid = (receipt["format"] == FORMAT and receipt["key"] == key
                 and receipt["object"] == digest_file(object_path)
                 and (TOOLS[0] is None or name not in OWN_INCLUDES or "includes" in receipt)
                 and all(included(path) == digest for path, digest in receipt.get("includes", ())))
        if valid and receipts is not None: receipts[object_path] = receipt
        return valid
    except (OSError, ValueError, KeyError, TypeError):
        return False


# Units with includes that the scan of the common header does not see. A build that leaves a receipt needs
# them: Clang lists them while it compiles, and the receipt of the object keeps them.
OWN_INCLUDES = frozenset({"runtime", "program", "stack watch"})


def _included(temporary):
    """Where the includes of a compiled temporary are noted until it is published."""
    return temporary.with_suffix(".includes")


def _discard(temporary):
    for path in (temporary, _included(temporary), temporary.with_suffix(".d")): path.unlink(missing_ok=True)


def native_jobs():
    """Maximum concurrent object compilations: UNI_NATIVE_JOBS or the CPU count."""
    value = os.environ.get("UNI_NATIVE_JOBS")
    if value is None:
        count = getattr(os, "process_cpu_count", os.cpu_count)
        return max(1, count() or 1)
    if not re.fullmatch(r"[0-9]+", value) or int(value) < 1:
        raise ValueError(f"UNI_NATIVE_JOBS must be a positive integer, not {value!r}")
    return int(value)


OBJECT_CACHE_VARIABLE = "CRANK_NATIVE_OBJECT_CACHE"
SHARED_FORMAT = "crank.shared-native-object.v1"
# A build that adds objects removes those used least recently above this size.
SHARED_CACHE_BYTES = 1 << 30
SHARED_PREFIX = "crank-v1-"
SHARED_ENTRY = re.compile(SHARED_PREFIX + r"[0-9a-f]{64}\.obj")
SHARED_TEMPORARY = ".new-" + SHARED_PREFIX


class SharedObjectCache:
    """Objects that builds with different output folders share, by explicit opt-in.

    An entry is one file, a JSON line and then the object, so one rename publishes
    it and no reader can pair an object with the receipt of another. Builds copy
    entries and never link to them: a damaged output cannot reach the shared folder.

    The key holds the key of the object in its output folder and what that key
    leaves out because the folder is private to one output: the shared libraries
    of the compiler and the includes of a unit with its own. Where
    the inputs cannot all be named, `reason` says why and the build compiles as if
    the option were unset. Failing to read or write an entry is never an error.
    """

    def __init__(self, directory):
        self.directory = Path(directory)
        self.reason = None       # why this build does not use the folder
        self.tools = []          # the files of the compiler and their state
        self.dependencies = []   # of the common header
        self.folder = None       # where relative dependency names resolve
        self._unchanged = None
        self._added = False

    @classmethod
    def from_environment(cls):
        """The cache the user chose, or None. A folder that others can write is an error, not a bypass."""
        value = os.environ.get(OBJECT_CACHE_VARIABLE)
        if not value or TOOLS[0] is not None and TOOLS[0].anew: return None
        directory = Path(value)
        if not directory.is_absolute():
            raise ValueError(f"{OBJECT_CACHE_VARIABLE} must be an absolute path, not {value!r}")
        cache = cls(directory)
        if host_target() != ELF:
            cache.reason = "only ELF hosts are supported"
            return cache
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            cache.directory = directory.resolve(strict=True)
            state = cache.directory.stat()
        except OSError as error:
            raise ValueError(f"{OBJECT_CACHE_VARIABLE}: cannot use {value!r}: {error.strerror}") from None
        if not stat.S_ISDIR(state.st_mode) or state.st_uid != os.geteuid() or state.st_mode & 0o022:
            raise ValueError(f"{OBJECT_CACHE_VARIABLE}: {value!r} must be a folder that you own "
                             "and that no other user or group can write")
        return cache

    def prepare(self, command, tool, dependencies, folder):
        """Name the inputs that every unit has, or record why this build cannot."""
        self.dependencies, self.folder = dependencies, Path(folder)
        try:
            self.reason = self.reason or self._uncertain(command, tool) or self._find_tools(tool)
        except (OSError, ValueError, SubprocessError) as error:
            self.reason = f"cannot identify the compiler: {type(error).__name__}"

    def _uncertain(self, command, tool):
        for name in sorted(os.environ):
            if name in {"LD_PRELOAD", "LD_AUDIT"} or name.startswith(("CCC_", "CLANG_")):
                return f"{name} is set"
        if any(re.fullmatch(r"-m(arch|cpu|tune)=native", option) for option in command):
            return "the options depend on the CPU of this machine"
        if "Configuration file:" in tool["driver"]:
            return "the compiler reads a configuration file"
        with open(tool["path"], "rb") as stream:
            if stream.read(4) != b"\x7fELF":
                return "the compiler is a script"  # it may do anything
        jobs = [_trace_words(line) for line in tool["driver"].splitlines() if line.lstrip().startswith('"')]
        if len(jobs) != 1 or jobs[0][1:2] != ["-cc1"] or str(Path(jobs[0][0]).resolve()) != tool["path"]:
            return "the compiler starts other programs"
        return self._relative(self.dependencies)

    def _relative(self, dependencies):
        """Only the generated files may be named relative to the output folder."""
        for path, _ in dependencies:
            if not os.path.isabs(path) and not re.fullmatch(r"[0-9a-f]{64}\.[ch]", path):
                return f"the include {path} depends on the output folder"
        return None

    def _find_tools(self, tool):
        # A distribution's clang is a small program: the code generator is in libLLVM.
        listed = run(["ldd", tool["path"]], check=True, capture_output=True, text=True, timeout=60).stdout
        if "not found" in listed: return "a library of the compiler is missing"
        paths = {tool["path"], *(os.path.realpath(path) for path in
                                 re.findall(r"(?:=> |^\s*)(/.*) \(0x[0-9a-f]+\)$", listed, re.MULTILINE))}
        if len(paths) < 2: return "the libraries of the compiler are unknown"
        self.tools = [(path, *self._state(path)) for path in sorted(paths)]
        return None

    @staticmethod
    def _state(path):
        # The change time also moves when a package restores the modification time.
        state = os.stat(path)
        return state.st_size, state.st_mtime_ns, state.st_ctime_ns

    def unit_key(self, key, name, command, source_path):
        """The shared key of one unit and its own dependencies; the key is None if it has no safe one."""
        source = source_path.read_text()
        if re.search(r"__(DATE|TIME|TIMESTAMP)__", source): return None, []
        # The scan of the common header covers a unit that only includes that header.
        # The runtime unit compiles more of it, and the others have includes of their own.
        own = []
        if name in {"runtime", "program", "stack watch"} or len(re.findall(r"#\s*(?:include|embed|import)", source)) != 1:
            own = dependency_identity(command, source_path)
            if self._relative(own): return None, []
        return content_key({"format": SHARED_FORMAT, "key": key, "tools": self.tools, "dependencies": own}), own

    def fetch(self, key, folder):
        """Copy a valid entry to a private temporary in folder: (path, digest), or None."""
        temporary = None
        try:
            entry = os.open(self.directory / (SHARED_PREFIX + key + ".obj"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with open(entry, "rb") as stream:
                state = os.fstat(entry)
                if not stat.S_ISREG(state.st_mode) or state.st_uid != os.geteuid() or state.st_mode & 0o022: return None
                line = stream.readline(4096)
                receipt = json.loads(line)
                if (receipt["format"] != SHARED_FORMAT or receipt["key"] != key or receipt["size"] < 1
                        or state.st_size != len(line) + receipt["size"]): return None
                digest = sha256()
                with NamedTemporaryFile(dir=folder, suffix=".o", delete=False) as copy:
                    temporary = Path(copy.name).absolute()
                    while block := stream.read(1 << 20):
                        digest.update(block)
                        copy.write(block)
                if digest.hexdigest() != receipt["object"]: return None
                os.utime(entry)  # the last use, for trim
            result, temporary = (temporary, receipt["object"]), None
            return result
        except (OSError, ValueError, KeyError, TypeError):
            return None
        finally:
            if temporary is not None: temporary.unlink(missing_ok=True)

    def unchanged(self, dependencies):
        """Whether files still are what the key says, after the compiler has read them."""
        try:
            return all(digest_file(self.folder / path) == digest for path, digest in dependencies)
        except OSError:
            return False

    def add(self, key, object_path, digest):
        """Publish one compiled object. The caller has waited for every compiler."""
        temporary = None
        try:
            if self._unchanged is None:
                self._unchanged = (self.unchanged(self.dependencies)
                                   and all(self._state(path) == tuple(state) for path, *state in self.tools))
            if not self._unchanged: return
            data = object_path.read_bytes()
            if sha256(data).hexdigest() != digest: return
            receipt = json.dumps({"format": SHARED_FORMAT, "key": key, "size": len(data), "object": digest})
            with NamedTemporaryFile(dir=self.directory, prefix=SHARED_TEMPORARY, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(receipt.encode() + b"\n")
                stream.write(data)
            temporary.replace(self.directory / (SHARED_PREFIX + key + ".obj"))
            self._added = True
        except OSError:
            pass  # a full or read-only disk only loses the reuse
        finally:
            if temporary is not None: temporary.unlink(missing_ok=True)

    def trim(self):
        """Bound the folder. Readers hold an open file, so removing an entry cannot break them."""
        if not self._added: return
        entries = []
        try:
            with os.scandir(self.directory) as found:
                for entry in found:
                    try: state = entry.stat(follow_symlinks=False)
                    except OSError: continue
                    if not stat.S_ISREG(state.st_mode): continue
                    if SHARED_ENTRY.fullmatch(entry.name): entries.append((state.st_mtime_ns, entry.name, state.st_size))
                    elif entry.name.startswith(SHARED_TEMPORARY) and state.st_mtime < time.time() - 86400:
                        os.unlink(entry.path)  # left by a build that was killed
            excess = sum(size for _, _, size in entries) - SHARED_CACHE_BYTES
            for _, name, size in sorted(entries):
                if excess <= 0: break
                os.unlink(self.directory / name)
                excess -= size
        except OSError:
            pass


# How long the C compiler may work on one unit, on a link or on a Wasm module.
COMPILER_SECONDS = 600


def _wait_for_compilers(futures):
    # A SIGINT delivered on a worker is handled by Python on the main thread.
    # Bound the condition wait so the main thread can run the signal handler
    # even when the signal did not interrupt its underlying OS wait.
    pending = futures
    while pending:
        pending = wait(pending, timeout=0.1).not_done


def run_links(commands, link, probe=None):
    """Wait for all jobs. Report link failures in order before a receipt failure."""
    if len(commands) <= 1 and probe is None:
        for command in commands: link(command)
        return None
    with ThreadPoolExecutor(max_workers=len(commands) + int(probe is not None)) as pool:
        try:
            pending = [pool.submit(worker(link), command) for command in commands]
            if probe is not None:
                pending.append(pool.submit(worker(probe), commands[0]))
            _wait_for_compilers(pending)
        except KeyboardInterrupt:
            stop_all()
            raise
    for future in pending[:len(commands)]: future.result()
    return pending[-1].result() if probe is not None else None


@contextmanager
def compiler_limit(work):
    """Say what the compiler was doing when its time ran out, not how it was started."""
    try:
        yield
    except TimeoutExpired as error:
        tool = Path(error.cmd[0]).name
        raise ValueError(f"{tool} did not finish {work} in {error.timeout:g} s, so the build stopped it") from None


def unit_description(name):
    kind, colon, path = name.partition(":")
    return f"the module {path}" if colon else {"runtime": "the C runtime", "entry": "the entry point of the program",
                                               "program": "the program, which is one C file here",
                                               "stack watch": "the stack overflow watch (c_stack_watch.h)"}[kind]


def _compile_object(name, compile_command, source_path, cache):
    """Compile one unit to a private temporary; the caller decides publication.

    Clang runs in the cache and gets the bare file name, so no object or bitcode
    module holds the folder of the build.
    """
    with NamedTemporaryFile(dir=cache, suffix=".o", delete=False) as stream:
        temporary = Path(stream.name).absolute()
    try:
        # CodeView otherwise records the private temporary's absolute name.
        if host_target() == COFF:
            compile_command = [*compile_command, "-Xclang", "-object-file-name=" + source_path.with_suffix(".o").name]
        rule = temporary.with_suffix(".d")
        listing = ["-MD", "-MF", str(rule), "-MT", "native"] if name in OWN_INCLUDES and TOOLS[0] is not None else []
        with compiler_limit(unit_description(name)):
            run([*compile_command, *listing, "-c", source_path.name, "-o", str(temporary)],
                check=True, capture_output=True, text=True, timeout=COMPILER_SECONDS, cwd=cache)
        # Never publish an empty result from a failed/misbehaving tool.
        if not temporary.stat().st_size:
            raise ValueError("Native compiler produced an empty object")
        if listing and rule.exists():
            read = rule_prerequisites(rule.read_text(), [source_path.name])
            rule.unlink()
            _included(temporary).write_text(json.dumps(read))
        return temporary, digest_file(temporary)
    except BaseException:
        _discard(temporary)
        raise


def _compile_shared(name, compile_command, source_path, cache, shared, key):
    """_compile_object, or a copy of the same object from the shared cache.

    Returns the temporary, its digest, whether it was copied, and the shared key
    under which the caller may publish a compiled object, if any.
    """
    shared_key, own = shared.unit_key(key, name, compile_command, source_path)
    if shared_key is not None and (found := shared.fetch(shared_key, cache)) is not None:
        if name in OWN_INCLUDES and TOOLS[0] is not None: _included(found[0]).write_text(json.dumps([path for path, _ in own]))
        return *found, True, None
    compiled = _compile_object(name, compile_command, source_path, cache)
    return *compiled, False, shared_key if shared_key is not None and shared.unchanged(own) else None


def _compile_now(compile_unit, *args):
    future = Future()
    try:
        future.set_result(compile_unit(*args))
    except Exception as error:
        future.set_exception(error)
    return future


NATIVE_LTO_MODES = ("auto", "none", "thin", "full")


@functools.cache
def release_thinlto_linker():
    """The ld.lld path a default release build links ThinLTO with, or None.

    Detected once per process: every release build asks, and the answer does
    not change while the compiler runs. Tests that patch PATH call
    `release_thinlto_linker.cache_clear()`. ld.lld links ELF only, so a
    macOS or Windows build keeps its own linker.
    """
    return shutil.which("ld.lld") if host_target() == ELF else None


def resolve_native_lto(mode, *, optimize, target):
    """Turn the requested LTO mode into the one a build uses.

    `auto` is the default: a native release build uses ThinLTO with the
    persistent backend cache when ld.lld is available, and otherwise compiles
    the whole program as one C unit (`none`). Debug builds and Wasm-only
    builds resolve to `none`. Explicit modes are returned unchanged.
    """
    if mode not in NATIVE_LTO_MODES:
        raise ValueError("native_lto must be auto, none, thin, or full")
    if mode != "auto":
        return mode
    if not optimize or target == "wasm":
        return "none"
    return "thin" if release_thinlto_linker() is not None else "none"


def lto_link_options(mode):
    if mode not in {"none", "thin", "full"}:
        raise ValueError("native_lto must be none, thin, or full")
    if mode == "none":
        return []
    if host_target() == COFF:
        # The MSVC driver requires the literal spelling "lld" for LTO.
        # An absolute executable path after -fuse-ld= is rejected.
        if not shutil.which("lld-link"):
            raise ValueError("Native LTO on Windows requires lld-link on PATH")
        return COFF.link_options()
    if host_target() == MACHO:
        # The Darwin driver selects -platform_version for the literal lld
        # spelling. An absolute path can select the old Apple linker dialect.
        if not shutil.which("ld64.lld"):
            raise ValueError("Native LTO on macOS requires ld64.lld on PATH")
        return ["-fuse-ld=lld"]
    linker = shutil.which("ld.lld")
    if linker is None:
        raise ValueError("Native LTO requires ld.lld on PATH")
    # LLD selects its flavor from argv[0]. A distro ld.lld alias may point at
    # the generic lld executable, whose basename must not replace the alias.
    return ["-fuse-ld=" + str(Path(linker).absolute())]


THINLTO_CACHE = "thinlto"
# LLD prunes the cache while linking: entries unused for a week are removed and
# the directory is kept under 1 GiB, so an output directory does not grow
# without bound across edits.
THINLTO_CACHE_POLICY = "prune_after=168h:cache_size_bytes=1g"


def thinlto_cache_directory(cache_root):
    return Path(cache_root) / ".native-cache" / THINLTO_CACHE


def coff_published_command(command, staging, published):
    """Key a staged Windows link by the paths its outputs and objects will have.

    The first link may read a mix of staged and previously published objects.
    Only relocate generated paths, keeping flags, export names and tools intact.
    """
    prefix = str(Path(staging) / ".native-cache") + os.sep
    thin = f"/lldltocache:{thinlto_cache_directory(staging)}"
    result = list(command)
    for index, arg in enumerate(command):
        if arg.startswith(prefix):
            result[index] = str(Path(published) / ".native-cache" / arg[len(prefix):])
        elif arg == thin:
            result[index] = f"/lldltocache:{thinlto_cache_directory(published)}"
    dest = command.index("-o") + 1
    result[dest] = str(Path(published) / Path(command[dest]).name)
    return result


def thinlto_cache_options(mode, cache_root):
    """Link options for LLD's persistent ThinLTO backend cache.

    A ThinLTO link runs the thin link (summary merge and import decisions) in
    full, then optimizes and code-generates each module in a backend job. LLD
    keys each backend job on the module's bitcode hash, the hashes and
    resolutions of every function it imports, the LTO configuration and the
    LLVM version, and reuses the native object of a matching job. Unchanged
    modules whose imports are unchanged therefore skip optimization and code
    generation while keeping cross-module inlining. The options are kept out
    of object cache keys: the cache path differs between staged and direct
    builds and does not change any object.
    """
    if mode != "thin":
        return []
    directory = thinlto_cache_directory(cache_root)
    directory.mkdir(parents=True, exist_ok=True)
    # Honour the same job bound as object compilation. Pass the COFF path
    # separately so commas in a Windows output directory survive the driver.
    if host_target() == COFF:
        return ["-Xlinker", f"/lldltocache:{directory}",
                f"-Wl,/lldltocachepolicy:{THINLTO_CACHE_POLICY}",
                f"-Wl,/opt:lldltojobs={native_jobs()}"]
    if host_target() == MACHO:
        return ["-Xlinker", "-cache_path_lto", "-Xlinker", str(directory),
                f"-Wl,--thinlto-cache-policy={THINLTO_CACHE_POLICY}",
                f"-Wl,--thinlto-jobs={native_jobs()}"]
    return [f"-Wl,--thinlto-cache-dir={directory}",
            f"-Wl,--thinlto-cache-policy={THINLTO_CACHE_POLICY}",
            f"-Wl,--thinlto-jobs={native_jobs()}"]


def thinlto_cache_entries(cache_root):
    directory = thinlto_cache_directory(cache_root)
    if not directory.is_dir():
        return set()
    return {path.name for path in directory.iterdir() if path.name.startswith("llvmcache-")}


def seed_thinlto_cache(canonical_root, staging_root):
    """Expose persistent ThinLTO entries to a staged link without writing them.

    Staged builds must leave the destination untouched on failure, so LLD
    writes to the staging cache. Entries are hard links where the filesystem
    allows it (staging is created beside the destination), else copies; LLD
    never rewrites an entry in place, so sharing the inode is safe.
    """
    source = thinlto_cache_directory(canonical_root)
    if not source.is_dir():
        return
    destination = thinlto_cache_directory(staging_root)
    destination.mkdir(parents=True, exist_ok=True)
    for entry in source.iterdir():
        if not entry.name.startswith("llvmcache-") or not entry.is_file():
            continue
        target = destination / entry.name
        if target.exists():
            continue
        try:
            os.link(entry, target)
        except OSError:
            shutil.copy2(entry, target)


@dataclass(frozen=True)
class NativeObjectSummary:
    """Facts for linking and session reporting, held only for this build."""
    command: tuple[str, ...]
    digests: dict[str, str]
    reused: int


def build_objects(emitter, output, command, *, cache_output=None, link_options=(), whole_program=None, stack_watch=None,
                  shared=None):
    """Compile each source module once, reusing valid content-addressed objects.

    All objects are PIC, so executable and shared links reuse exactly the same
    objects. Runtime state has one definition, while runtime functions/helpers
    retain local linkage. Generic specializations occur once in their defining
    module, as selected by the already-monomorphized IR. A SharedObjectCache in
    `shared` supplies objects that this output does not have yet.
    """
    jobs = native_jobs()
    output = Path(output)
    canonical_cache = output / ".native-cache"
    cache = Path(cache_output) / ".native-cache" if cache_output is not None else canonical_cache
    cache.mkdir(parents=True, exist_ok=True)
    if os.sep in command[0]: command = [str(Path(command[0]).absolute()), *command[1:]]
    # The folder of the build stays out of objects, so equal sources give equal files anywhere.
    # A prefix map would also rewrite the source paths that a debug build names for debuggers.
    # The caller chose -fPIE for a build that links only a program (Hardening.compile_options).
    if host_target() == COFF:
        # lld-link does not incrementally link. Disable Clang's COFF timestamp
        # and keep the working directory out of CodeView's recorded command.
        command = [*command, "-mno-incremental-linker-compatible", "-ffile-compilation-dir=."]
    else:
        position = "-fPIE" in command or "-fPIC" in command
        command = [*command, *([] if position else ["-fPIC"]), DEBUG_FOLDER]
    header_text = ("#ifdef UNI_NATIVE_RUNTIME\n"
                   '#define UNI_RUNTIME_STORAGE __attribute__((visibility("hidden")))\n'
                   '#else\n#define UNI_RUNTIME_STORAGE extern __attribute__((visibility("hidden")))\n'
                   "#define UNI_RUNTIME_INIT(...)\n#endif\n" + emitter.native_header)
    header = cache / (sha256(header_text.encode()).hexdigest() + ".h")
    if not header.exists() or header.read_text() != header_text:
        write_atomic(header, header_text)
    # The tool identity and include scan are independent subprocesses, so run
    # them concurrently; both still execute in full on every build. Only this
    # thread records profile scopes, and the executor joins before returning,
    # so a dependency failure still surfaces first and leaves no worker behind.
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            pending_identity = executor.submit(worker(tool_identity), command[0])
            with phase("native dependencies"):
                dependencies = dependency_identity(command, header)
            link_identity = {"options": list(link_options)}
            for option in link_options:
                if option.startswith("-fuse-ld="):
                    if option == "-fuse-ld=lld":
                        # Clang may prefer the linker beside the driver to PATH.
                        name = "ld64.lld" if host_target() == MACHO else "lld-link"
                        selected = run([command[0], f"-print-prog-name={name}"], check=True,
                                       capture_output=True, text=True, timeout=60).stdout.strip()
                        linker = _driver_linker_path(selected)
                    else:
                        linker = Path(option.split("=", 1)[1])
                    resolved = linker.resolve()
                    link_identity["linker"] = {"path": str(linker), "resolved_path": str(resolved),
                                               "binary": digest_file(resolved)}
            with phase("native tool identity"):
                _wait_for_compilers((pending_identity,))
                compiler_identity = pending_identity.result()
                emitter.native_linking = compiler_identity.pop("linking", None)
        except KeyboardInterrupt:
            stop_all()
            raise
    emitter.native_tool = compiler_identity  # build.json names the Clang of this build
    # The binaries that this build has read once. Its links ask tool_digest and do not read them again.
    emitter.native_digests = digests = _ToolDigests()
    for tool, place in ((compiler_identity, "path"), (link_identity.get("linker"), "resolved_path")):
        if isinstance(tool, dict) and isinstance(tool.get(place), str) and isinstance(tool.get("binary"), str):
            digests[tool[place]] = tool["binary"]
    if TOOLS[0] is not None:
        TOOLS[0].read([path for path, _ in dependencies])
        if "linker" in link_identity: TOOLS[0].ran(link_identity["linker"]["path"])
    base = {"format": FORMAT, "command": command, "tool": compiler_identity,
            "link": link_identity, "dependencies": dependencies}
    include = f'#include "{header.name}"\n'
    unit_key = _unit_keys(base, include)
    if shared is not None: shared.prepare(command, compiler_identity, dependencies, cache)
    sharing = shared is not None and shared.reason is None
    # Keep only references to module bodies here. Concatenating every source
    # up front retains a second full copy of the emitted C while objects are
    # compiled one at a time.
    # A unit is reported by its source file, but its order and its key come from a
    # name without folders (CBackend.unit_names).
    stable = getattr(emitter, "unit_names", {})
    units = [("runtime", "runtime", "#define UNI_NATIVE_RUNTIME\n" + include)]
    # A module whose functions were all specialized or folded elsewhere has a blank
    # body. Its unit would be the shared header alone, which defines no symbol
    # outside the runtime unit, so no compiler is started for it (as for a blank entry).
    units += sorted((("module:" + name, "module:" + stable.get(name, name), body)
                     for name, body in emitter.native_modules.items() if body.strip()),
                    key=lambda unit: unit[1])
    if emitter.native_entry.strip():
        units.append(("entry", "entry", emitter.native_entry))
    if whole_program is not None:
        units = [("program", "program", whole_program)]
    if stack_watch is not None: units.append(("stack watch", "stack watch", stack_watch))
    # Units are scheduled in order. With one job each compile runs inline before
    # the next unit is materialized; otherwise compiles overlap on a bounded pool
    # (subprocesses release the GIL). Publication waits for every scheduled
    # compile and then follows unit order, so objects, reports, receipts and the
    # reported failure match a sequential build.
    from crank_lang.support.compiler_profile import active
    entries, objects, reports = [], [], []
    pool, stop, compiling_started = None, threading.Event(), False

    known = dict(dependencies)
    validated, object_digests = {}, {}

    def publish(entry):
        key, canonical_object, copied = entry["key"], entry["canonical"], False
        object_path, receipt_path = cache / (key + ".o"), cache / (key + ".json")
        if entry["reused"]:
            object_path = canonical_object
            receipt = validated[object_path]
            if active(): active().add_counter("native_objects_reused")
        else:
            temporary, object_digest, *outcome = entry["future"].result()
            copied, shared_key = outcome or (False, None)
            temporary.replace(object_path)
            included, note = {}, _included(temporary)
            if entry["name"] in OWN_INCLUDES and note.exists():
                included = {"includes": [(path, known.get(path) or digest_file(cache / path)) for path in json.loads(note.read_text())]}
                note.unlink()
            receipt = {"format": FORMAT, "key": key, "object": object_digest, **included}
            write_atomic(receipt_path, json.dumps(receipt) + "\n")
            if shared_key is not None: shared.add(shared_key, object_path, object_digest)
            if active(): active().add_counter("native_objects_shared" if copied else "native_objects_compiled")
        if TOOLS[0] is not None and entry["name"] in OWN_INCLUDES:
            if "includes" in receipt: TOOLS[0].read([path for path, _ in receipt["includes"]])
            else: TOOLS[0].complete = False
        object_digests[str(object_path)] = receipt["object"]
        objects.append(object_path)
        reports.append({"module": entry["name"], "key": key, "reused": entry["reused"] or copied,
                        "object": str(canonical_object), **({"shared": True} if copied else {})})

    try:
        with ExitStack() as compiling:
            for name, stable_name, body in units:
                if stop.is_set():
                    break  # a sequential build would not reach later units
                prepend = name not in {"runtime", "program", "stack watch"}
                key = unit_key(stable_name, body, prepend)
                canonical_object = canonical_cache / (key + ".o")
                # The scan ran in cache. A unit with its own includes lists the common header by its bare name.
                reused = cached_object_valid(canonical_object, canonical_cache / (key + ".json"), key, name, known,
                                             folder=cache, receipts=validated)
                entry = {"name": name, "key": key, "reused": reused,
                         "canonical": canonical_object, "future": None}
                entries.append(entry)
                if reused:
                    continue
                source = include + body if prepend else body
                # Debug info and bitcode hold this name. The key depends on the machine; the text does not.
                source_path = cache / (content_key([stable_name, source]) + ".c")
                entry["source"], entry["source_existed"] = source_path, source_path.exists()
                write_atomic(source_path, source)
                del source
                if not compiling_started:
                    compiling_started = True
                    # One wall-clock scope from the first compiler launch until
                    # every launched compile has finished. Worker threads never
                    # touch the thread-local recorder.
                    compiling.enter_context(phase("native compilation"))
                compile_unit, arguments = _compile_object, (name, command, source_path, cache)
                if sharing: compile_unit, arguments = _compile_shared, (*arguments, shared, key)
                if jobs == 1:
                    future = _compile_now(compile_unit, *arguments)
                else:
                    if pool is None:
                        pool = ThreadPoolExecutor(max_workers=jobs, thread_name_prefix="uni-native")
                    future = pool.submit(worker(compile_unit), *arguments)
                future.add_done_callback(
                    lambda done: stop.set() if not done.cancelled() and done.exception() else None)
                entry["future"] = future
            futures = [entry["future"] for entry in entries if entry["future"] is not None]
            if stop.is_set():
                # A unit before the failed one can still be pending: its worker
                # took it but did not start it. It must run, because it decides
                # which failure is first. Only later units are cancelled.
                failed = next(index for index, future in enumerate(futures)
                              if future.done() and future.exception() is not None)
                for future in futures[failed + 1:]:
                    future.cancel()
            _wait_for_compilers(futures)
            failure = next((index for index, entry in enumerate(entries)
                            if entry["future"] is not None and not entry["future"].cancelled()
                            and entry["future"].exception() is not None), None)
            if failure is not None:
                # Units a sequential build never reaches leave no new sources;
                # earlier units are published exactly as it would publish them.
                for entry in entries[failure + 1:]:
                    if "source" in entry and not entry["source_existed"]:
                        entry["source"].unlink(missing_ok=True)
                for entry in entries[:failure]:
                    publish(entry)
                entries[failure]["future"].result()
        for entry in entries:
            publish(entry)
    except KeyboardInterrupt:
        stop_all()  # or the pool would wait for the compilers
        raise
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        # Successful but unpublished compiles leave no temporaries.
        for entry in entries:
            future = entry["future"]
            if future is not None and future.done() and not future.cancelled() \
                    and future.exception() is None:
                _discard(future.result()[0])
    write_atomic(cache / "build.json", json.dumps({"format": FORMAT, "command": command,
                 "link": link_identity, "units": reports,
                 # Only for a build that asked: whether it could use the shared folder.
                 **({} if shared is None else {"shared_cache": shared.reason or "used"})}, indent=2) + "\n")
    if sharing: shared.trim()
    emitter.native_objects = NativeObjectSummary(tuple(command), object_digests,
                                                 sum(unit["reused"] for unit in reports))
    return objects


def publish_cache(staging, output):
    """Publish staged cache files only after all requested builds succeeded."""
    staged = Path(staging) / ".native-cache"
    if not staged.is_dir():
        return
    destination = Path(output) / ".native-cache"
    destination.mkdir(parents=True, exist_ok=True)
    # Publish the summary last, after all newly referenced objects and receipts.
    for path in sorted(staged.iterdir(), key=lambda path: path.name == "build.json"):
        if path.is_dir():
            # The ThinLTO cache is a directory of independent entries: merge
            # them, keeping entries the destination already holds.
            merged = destination / path.name
            merged.mkdir(exist_ok=True)
            for entry in path.iterdir():
                if not (merged / entry.name).exists():
                    entry.replace(merged / entry.name)
            continue
        path.replace(destination / path.name)


def foreign_object_inputs(paths):
    """Validate explicit native relocatables and regular static archives.

    Archives stay link inputs: members are validated in-place and are never
    flattened or reordered. GNU and BSD symbol/name tables are metadata, not
    object members; for an ELF link checked_archive makes a new symbol table.
    """
    import platform
    import sys
    if paths and sys.platform == "darwin":
        return _macho_object_inputs(paths, platform.machine())
    if paths and sys.platform == "win32":
        from crank_lang.backends.c.coff_objects import validate
        arch = platform.machine().lower()
        machines = {"amd64": 0x8664, "x86_64": 0x8664, "arm64": 0xaa64, "aarch64": 0xaa64}
        if arch not in machines:
            raise ValueError(f"Unsupported COFF target: {arch}")
        return _object_inputs(paths, machines[arch], validate)
    if paths and (not sys.platform.startswith("linux") or native_elf_kind() is None):
        raise ValueError("Foreign objects require a supported Linux ELF, Windows COFF or macOS Mach-O target")
    return _object_inputs(paths, native_elf_kind(), _validate_native_elf)


def native_elf_kind():
    """(ELF class, machine) of the objects for this host, or None."""
    import platform
    return {"x86_64": (2, 62), "aarch64": (2, 183), "i386": (1, 3),
            "i686": (1, 3), "armv7l": (1, 40), "riscv64": (2, 243)}.get(platform.machine())


def _macho_object_inputs(paths, arch):
    """A native Darwin link accepts only thin objects matching the host CPU."""
    from crank_lang.backends.c.macho_objects import validate
    cpus = {"x86_64": (0x01000007, 3), "arm64": (0x0100000c, 0)}
    if arch not in cpus:
        raise ValueError(f"Unsupported Mach-O target: {arch}")
    return _object_inputs(paths, cpus[arch], validate)


def _object_inputs(paths, expected, validate):
    import stat
    inputs = []
    for value in paths:
        invocation = Path(value).absolute()
        resolved = invocation.resolve(strict=True)
        if invocation.suffix not in {".o", ".a"} or not stat.S_ISREG(resolved.stat().st_mode):
            raise ValueError(f"Foreign input must be a regular .o or .a file: {invocation}")
        data = resolved.read_bytes()
        if invocation.suffix == ".o":
            validate(data, expected, invocation)
        else:
            _validate_native_archive(data, expected, invocation, validate)
        inputs.append({"path": str(invocation), "resolved_path": str(resolved),
                       "sha256": sha256(data).hexdigest()})
    return inputs


def windows_sqlite_library():
    """Only the SDK version selected by a Visual Studio developer shell."""
    root = Path(os.environ.get("WindowsSdkDir", ""))
    version = os.environ.get("WindowsSDKVersion", "").rstrip("/\\")
    if not root.is_absolute() or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version):
        raise ValueError("expected absolute WindowsSdkDir and numeric WindowsSDKVersion")
    return root / "Lib" / version / "um/x64/winsqlite3.lib"


def _windows_sqlite_input():
    # The import library is the link input. The system DLL may be updated
    # independently and is not part of the build receipt.
    path = windows_sqlite_library()
    resolved = _library_path(path)
    data = resolved.read_bytes()
    dumpbin = shutil.which("dumpbin")
    if not dumpbin:
        raise ValueError("cannot find dumpbin in the Visual Studio developer shell")
    headers = run([dumpbin, "/nologo", "/headers", str(resolved)], check=True,
                  capture_output=True, timeout=60, env={**os.environ, "VSLANG": "1033"}).stdout
    # Ordinary COFF members have a different header. Inspect the machine
    # and DLL fields of all short imports, including mixed-provider archives.
    machines = {x.lower() for x in re.findall(rb"^\s*machine\s*:\s*([0-9a-f]+)\b", headers, re.I | re.M)}
    dlls = {x.lower() for x in re.findall(rb"^\s*dll name\s*:\s*(\S+)", headers, re.I | re.M)}
    if machines != {b"8664"} or dlls != {b"winsqlite3.dll"}:
        raise ValueError(f"{path} lacks matching x64 winsqlite3.dll import records")
    return path, resolved, data


def macos_sdk():
    """Find the active macOS SDK, respecting an explicit Clang sysroot."""
    root = os.environ.get("SDKROOT")
    if not root or root == "/":
        try:
            query = run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], capture_output=True,
                        text=True, timeout=60)
        except (OSError, TimeoutExpired) as exc:
            raise ValueError(f"cannot locate macOS SDK using xcrun: {exc}") from exc
        if query.returncode:
            raise ValueError(f"cannot locate macOS SDK: {query.stderr.strip()}")
        root = query.stdout.strip()
    if not Path(root).is_absolute():
        raise ValueError(f"expected an absolute macOS SDK path, got {root!r}")
    return Path(root)


def _library_path(path):
    # Watch the path the driver chose before following a possible symlink.
    from crank_lang.frontend.target_files import asked
    asked(path)
    return path.resolve(strict=True)


def _library_search(compiler):
    """Advertised Linux directories for watch hints, never for choosing link inputs."""
    try:
        lines = run([compiler, "-print-search-dirs"], check=True, capture_output=True,
                    text=True, timeout=5).stdout.splitlines()
    except (OSError, SubprocessError, UnicodeError): return ()
    for line in lines:
        if line.startswith("libraries: ="):
            paths = map(Path, line.removeprefix("libraries: =").split(os.pathsep))
            # Bound the number of extra filesystem probes per requested filename.
            return tuple(dict.fromkeys(path for path in paths if path.is_absolute()))[:64]
    return ()


def system_libraries(compiler, names, libraries, watched=None):
    """Discover the search path at most once per watched build, never on an idle poll."""
    search = ()
    if (watched is not None and platform.system() == "Linux"
            and (names or any(library.inputs.systems for library in libraries))):
        search = _library_search(compiler)
    selected = link_library_inputs(names, compiler, watched, search)
    if libraries: selected += c_input_systems(libraries, compiler, watched, search)
    return selected


def _driver_library(compiler, file, watched, search):
    # A missing library gives only its basename. Ask for the previous path
    # before the lookup, so a restoration during or after the check wakes
    # the watch. Always let the driver decide what to link.
    if watched is not None:
        from crank_lang.frontend.target_files import asked
        if file in watched: asked(watched[file])
        # Observe missing candidates before lookup. Even the first failed
        # build can then recover, or a new earlier match can shadow a hit.
        for folder in search:
            candidate = folder / file
            asked(candidate)
            if os.path.exists(candidate): break
    path = Path(run([compiler, f"-print-file-name={file}"], check=True, capture_output=True,
                    text=True, timeout=60).stdout.strip())
    if watched is not None and path.is_absolute(): watched[file] = path
    return path


def _sdk_stub(sdk_lib, name):
    from crank_lang.frontend.target_files import asked
    stub = sdk_lib / ("libSystem.tbd" if name == "c" else f"lib{name}.tbd")
    asked(stub)
    return stub


def link_library_inputs(names, compiler, watched=None, search=()):
    """The system library behind each --link-library NAME, as the linker driver finds it.

    The file is recorded with its digest, not staged: the loader reads the
    system's own copy at run time. libc.so may be a linker script.
    """
    import re
    inputs = []
    sdk_lib = None
    for name in names:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_+.-]*", name):
            raise ValueError(f"--link-library takes a name such as z, as in -lz: {name!r}")
        found = None
        if host_target() == MACHO:
            # Resolve one SDK per link. Its text stubs describe the system
            # dylibs, including libc (part of libSystem).
            if sdk_lib is None:
                sdk_lib = macos_sdk() / "usr/lib"
            stub = _sdk_stub(sdk_lib, name)
            if stub.is_file():
                found = stub
            elif name == "c":
                raise ValueError(f"--link-library c: missing macOS SDK stub {stub}")
        if found is None:
            for file in (f"lib{name}.so", f"lib{name}.a"):
                found = _driver_library(compiler, file, watched, search)
                if found.is_absolute(): break
            else: raise ValueError(f"--link-library {name}: the linker finds no lib{name}.so or lib{name}.a")
        resolved = _library_path(found)
        inputs.append({"name": name, "path": str(found), "resolved_path": str(resolved),
                       "sha256": digest_file(resolved)})
    return inputs


# SHT_LLVM_LINKER_OPTIONS and SHT_LLVM_DEPENDENT_LIBRARIES
_ELF_LINKER_REQUESTS = frozenset({0x6fff4c01, 0x6fff4c04})


def c_input_target(libraries=()):
    """The name of this host in c-inputs.toml, or None where no library may bring C."""
    import platform
    import sys
    from crank_lang.frontend.c_inputs import TARGETS
    machine = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(platform.machine().lower())
    # Manifest object and archive validation is ELF-only. A Windows
    # collection has to name the supported system input explicitly.
    if sys.platform == "win32" and machine == "x86_64" and libraries and all(
            not lib.inputs.files and all(item.name == "sqlite3" for item in lib.inputs.systems)
            for lib in libraries):
        return "x86_64-windows"
    if sys.platform == "darwin" and machine and not any(lib.inputs.files for lib in libraries):
        return f"{machine}-macos"
    return target if sys.platform == "linux" and (target := f"{machine}-linux") in TARGETS else None


def c_input_files(libraries, target):
    """The objects of the accepted libraries for this target, in link order, as foreign_object_inputs records them."""
    from crank_lang.backends.c.c_input_objects import defined_names, replaced_names
    from crank_lang.frontend.c_inputs import pinned_bytes
    from crank_lang.frontend.frontend import Fault
    found = []
    for library in libraries:
        files = [item for item in library.inputs.files if item.target == target]
        if library.inputs.files and not files:
            raise Fault("E824", f"{library.name} has no C input for {target}: its files are for "
                        + ", ".join(sorted({item.target for item in library.inputs.files})), library.token)
        pinned = dict(library.inputs.digests)
        for item in files:
            path = Path(library.root) / item.path
            try: names = defined_names(pinned_bytes(library.root, library.inputs, item.path), item.path, target)
            except ValueError as error: raise Fault("E823", f"C input {library.name}:{item.path}: {error}", library.token) from None
            found.append({"path": str(path), "resolved_path": str(path.resolve(strict=True)), "sha256": pinned[item.path].removeprefix("sha256:"),
                          "library": library.name, "file": item.path, "version": item.version, "license": item.license,
                          "replaces": replaced_names(names)})
    return found


def macos_stub_soname(data):
    """The dylib basename of the main SDK stub. The linker checks the target slice."""
    try:
        text = data.decode("utf-8").strip()
        if text.startswith("{"):
            stub = json.loads(text)
            if stub["tapi_tbd_version"] != 5: return None
            names = {row["name"] for row in stub["main_library"]["install_names"]}
        else:
            # YAML stubs may embed additional libraries as later documents.
            header, _, body = text.partition("\n")
            if header.rstrip() not in ("--- !tapi-tbd", "--- !tapi-tbd-v3"): return None
            main = re.split(r"^(?:---|\.\.\.)", body, maxsplit=1, flags=re.MULTILINE)[0]
            names = set()
            for value in re.findall(r"^install-name:[ \t]*(.*)$", main, re.MULTILINE):
                value = value.strip()
                if len(value) > 1 and value[0] in ("'", '"') and value[-1] == value[0]:
                    value = value[1:-1]
                names.add(value)
        if len(names) == 1:
            match = re.fullmatch(r"/usr/lib/(lib[A-Za-z0-9_+.-]+\.dylib)", names.pop())
            if match: return match[1]
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def c_input_systems(libraries, compiler, watched=None, search=()):
    """The system libraries of the accepted libraries. The linker gets exactly the file that was looked at."""
    from crank_lang.frontend.frontend import Fault
    found = {}
    target = host_target()
    darwin = target == MACHO
    sdk_lib = None
    for library in libraries:
        for item in library.inputs.systems:
            wanted = f"{library.name} wants {' or '.join(item.soname) or 'libc'}"
            if target == COFF and (item.name != "sqlite3" or "winsqlite3.dll" not in item.soname):
                raise Fault("E824", f"{wanted}. Windows x64 requires sqlite3 with winsqlite3.dll in soname", library.token)
            if item.name not in found:
                if target == COFF:
                    try:
                        path, resolved, data = _windows_sqlite_input()
                    except (ValueError, OSError, RuntimeError, SubprocessError) as error:
                        raise Fault("E824", f"cannot read Windows SDK winsqlite3.lib: {error}. {wanted}", library.token,
                                    "Use a Visual Studio x64 developer shell with the Windows SDK and dumpbin.") from None
                    soname = "winsqlite3.dll"
                elif darwin:
                    path = item.name
                    try:
                        if sdk_lib is None:
                            sdk_lib = macos_sdk() / "usr/lib"
                        path = _sdk_stub(sdk_lib, item.name)
                        resolved = path.resolve(strict=True)
                        data = resolved.read_bytes()
                    except (ValueError, OSError, RuntimeError) as error:
                        raise Fault("E824", f"cannot read macOS SDK stub for {path}: {error}. {wanted}", library.token,
                                    "Check the selected macOS SDK and SDKROOT.") from None
                    soname = None if item.name == "c" else macos_stub_soname(data)
                else:
                    file = f"lib{item.name}.so"
                    try:
                        path = _driver_library(compiler, file, watched, search)
                    except (OSError, SubprocessError, UnicodeError) as error:
                        raise Fault("E824", f"cannot locate {file} using {compiler}: {error}. {wanted}", library.token,
                                    f"Check the compiler driver with {compiler} -print-file-name={file}.") from None
                    if not path.is_absolute():
                        raise Fault("E824", f"the system has no {file} to link: {wanted}", library.token,
                                    f"Install the development package of {item.name}, for example lib{item.name}-dev on Debian and Ubuntu.")
                    try:
                        resolved = _library_path(path)
                        data = resolved.read_bytes()
                    except (OSError, RuntimeError, ValueError) as error:
                        raise Fault("E824", f"cannot read {path} selected by {compiler}: {error}. {wanted}", library.token,
                                    f"Check that {compiler} -print-file-name={file} names a readable library file.") from None
                    # libc.so may be a linker script, so the driver finds libc itself.
                    soname = None if item.name == "c" else elf_soname(data)
                found[item.name] = {"name": item.name, "path": str(path), "resolved_path": str(resolved), "sha256": sha256(data).hexdigest(),
                                    "exact": item.name != "c", "soname": soname, "libraries": []}
            record = found[item.name]
            if item.name != "c" and record["soname"] not in item.soname:
                missing = "no SDK stub with a dylib install name" if darwin else "no shared library with a SONAME for this machine"
                raise Fault("E824", f"{record['path']} is {record['soname'] or missing}, and {wanted}", library.token,
                            f"Install a version of {item.name} that {library.name} was written for.")
            record["libraries"].append({"library": library.name, "version": item.version, "license": item.license})
    return list(found.values())


def elf_soname(data):
    """DT_SONAME of a shared ELF library for this machine, or None for any other file."""
    import platform
    import struct
    import sys
    machine = {"x86_64": 62, "aarch64": 183}.get(platform.machine())
    endian = "<" if sys.byteorder == "little" else ">"
    try:
        if data[:7] != b"\x7fELF\x02" + (b"\x01" if endian == "<" else b"\x02") + b"\x01": return None
        if struct.unpack_from(endian + "HH", data, 16) != (3, machine): return None
        table, = struct.unpack_from(endian + "Q", data, 32)
        size, count = struct.unpack_from(endian + "HH", data, 54)
        parts = [struct.unpack_from(endian + "IIQQQQ", data, table + size * index) for index in range(count)]
        entries = {}
        for kind, _, offset, _, _, length in parts:
            if kind != 2: continue  # PT_DYNAMIC
            for start in range(offset, offset + length, 16):
                tag, value = struct.unpack_from(endian + "QQ", data, start)
                if tag == 0: break
                entries.setdefault(tag, value)
        strings, name = entries[5], entries[14]  # DT_STRTAB, DT_SONAME
        for kind, _, offset, address, _, length in parts:
            if kind == 1 and address <= strings < address + length:  # PT_LOAD
                start = offset + strings - address + name
                return data[start:data.index(b"\0", start)].decode("ascii")
    except (struct.error, KeyError, ValueError): pass
    return None


def _validate_native_elf(data, expected, invocation):
    """Validate a complete enough ELF header/section table for one ET_REL."""
    import struct
    import sys
    if (len(data) < 52 or data[:4] != b"\x7fELF" or data[4] not in {1, 2}
            or data[5] not in {1, 2} or data[6] != 1):
        raise ValueError(f"Foreign member must be native ELF ET_REL: {invocation}")
    elf_class, encoding = data[4], data[5]
    endian = "<" if encoding == 1 else ">"
    kind, machine = struct.unpack_from(endian + "HH", data, 16)
    native_endian = 1 if sys.byteorder == "little" else 2
    if kind != 1 or (elf_class, machine) != expected or encoding != native_endian:
        raise ValueError(f"Foreign member must be matching native ELF ET_REL: {invocation}")
    if struct.unpack_from(endian + "I", data, 20)[0] != 1:
        raise ValueError(f"Malformed ELF version in foreign input: {invocation}")
    if elf_class == 2:
        if len(data) < 64:
            raise ValueError(f"Malformed ELF header in foreign input: {invocation}")
        shoff = struct.unpack_from(endian + "Q", data, 40)[0]
        ehsize = struct.unpack_from(endian + "H", data, 52)[0]
        shentsize, shnum = struct.unpack_from(endian + "HH", data, 58)
        sh_size_offset, min_shentsize = 32, 64
    else:
        shoff = struct.unpack_from(endian + "I", data, 32)[0]
        ehsize = struct.unpack_from(endian + "H", data, 40)[0]
        shentsize, shnum = struct.unpack_from(endian + "HH", data, 46)
        sh_size_offset, min_shentsize = 20, 40
    if (ehsize < (64 if elf_class == 2 else 52) or shoff < ehsize
            or shentsize < min_shentsize):
        raise ValueError(f"Malformed ELF section table in foreign input: {invocation}")
    if shnum == 0:
        # ELF extended section counts are stored in section zero's sh_size.
        if shoff + shentsize > len(data):
            raise ValueError(f"Truncated ELF section table in foreign input: {invocation}")
        fmt = endian + ("Q" if elf_class == 2 else "I")
        shnum = struct.unpack_from(fmt, data, shoff + sh_size_offset)[0]
    if shnum == 0 or shoff + shentsize * shnum > len(data):
        raise ValueError(f"Truncated ELF section table in foreign input: {invocation}")
    # LLD obeys both (Clang writes the second for #pragma comment(lib, ...)): the program would load a
    # library that no option and no receipt names.
    for start in range(shoff, shoff + shentsize * shnum, shentsize):
        if struct.unpack_from(endian + "I", data, start + 4)[0] in _ELF_LINKER_REQUESTS:
            raise ValueError(f"Foreign object asks the linker for a further library or option: {invocation}; "
                             "remove #pragma comment(lib, ...) and name the library in the build")


_GNU_AR_MAGIC = b"!<arch>\n"
_THIN_AR_MAGIC = b"!<thin>\n"
_AR_HEADER_SIZE = 60
_AR_SYMBOL_TABLES = frozenset({"/", "/SYM64/", "__.SYMDEF", "__.SYMDEF SORTED",
                               "__.SYMDEF_64", "__.SYMDEF_64 SORTED"})


def _validate_gnu_string_table(table, invocation):
    offset = 0
    starts = set()
    while offset < len(table):
        if table[offset:offset + 1] == b"\n":
            offset += 1
            continue
        starts.add(offset)
        end = table.find(b"/\n", offset)
        if end < 0:
            raise ValueError(f"Malformed GNU archive name table: {invocation}")
        if end == offset:
            raise ValueError(f"Malformed GNU archive name table: {invocation}")
        offset = end + 2
    return starts


def _gnu_long_name(table, starts, offset, invocation):
    if table is None or offset not in starts:
        raise ValueError(f"Invalid GNU archive member name offset: {invocation}")
    end = table.find(b"/\n", offset)
    if end < 0 or end == offset:
        raise ValueError(f"Malformed GNU archive member name: {invocation}")
    try:
        return table[offset:end].decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"Invalid GNU archive member name encoding: {invocation}") from error


def _validate_native_archive(data, expected, invocation, validate):
    """Validate GNU/BSD archive framing and every nonmetadata object member; the members as (name, bytes)."""
    if data.startswith(_THIN_AR_MAGIC):
        raise ValueError(f"Thin archives are unsupported: {invocation}")
    if not data.startswith(_GNU_AR_MAGIC):
        raise ValueError(f"Foreign archive must be a regular ar archive: {invocation}")
    offset, string_table, string_starts, objects = len(_GNU_AR_MAGIC), None, None, []
    while offset < len(data):
        if offset + _AR_HEADER_SIZE > len(data):
            raise ValueError(f"Truncated archive member header: {invocation}")
        header = data[offset:offset + _AR_HEADER_SIZE]
        if header[58:60] != b"`\n":
            raise ValueError(f"Malformed archive member header: {invocation}")
        if not header[:16].isascii(): raise ValueError(f"Malformed archive member name: {invocation}")
        raw_name = header[:16].decode("ascii").strip()
        for field, base in ((header[16:28], 10), (header[28:34], 10),
                            (header[34:40], 10), (header[40:48], 8)):
            value = field.strip()
            allowed = b"01234567" if base == 8 else b"0123456789"
            if value and any(byte not in allowed for byte in value):
                raise ValueError(f"Malformed archive member metadata: {invocation}")
        size_field = header[48:58].strip()
        if not size_field or not size_field.isdigit():
            raise ValueError(f"Malformed archive member size: {invocation}")
        member_size = int(size_field)
        payload_start = offset + _AR_HEADER_SIZE
        payload_end = payload_start + member_size
        if payload_end > len(data):
            raise ValueError(f"Truncated archive member: {invocation}")
        payload = data[payload_start:payload_end]
        name = raw_name.rstrip("/") if raw_name not in {"/", "//", "/SYM64/"} else raw_name
        object_start = payload_start
        if raw_name == "//":
            if string_table is not None:
                raise ValueError(f"Duplicate GNU archive name table: {invocation}")
            string_starts = _validate_gnu_string_table(payload, invocation)
            string_table = payload
        elif raw_name in _AR_SYMBOL_TABLES:
            pass
        elif raw_name.startswith("#1/"):
            length = raw_name[3:]
            if not length.isdigit() or int(length) <= 0 or int(length) > member_size:
                raise ValueError(f"Malformed BSD archive member name: {invocation}")
            name_bytes = payload[:int(length)].rstrip(b"\x00")
            try:
                name = name_bytes.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError(f"Invalid BSD archive member name encoding: {invocation}") from error
            object_start += int(length)
            if name in _AR_SYMBOL_TABLES:
                pass
            else:
                validate(data[object_start:payload_end], expected, invocation)
                objects.append((name, data[object_start:payload_end]))
        elif raw_name.startswith("/") and raw_name[1:].isdigit():
            name = _gnu_long_name(string_table, string_starts, int(raw_name[1:]), invocation)
            validate(payload, expected, invocation)
            objects.append((name, payload))
        elif raw_name.startswith("/"):
            raise ValueError(f"Unsupported archive metadata/member name {raw_name!r}: {invocation}")
        elif name not in _AR_SYMBOL_TABLES:
            validate(payload, expected, invocation)
            objects.append((name, payload))
        offset = payload_end + (member_size & 1)
        if offset > len(data) or (member_size & 1 and data[payload_end:offset] not in (b"\n", b"\x00")):
            raise ValueError(f"Malformed archive member padding: {invocation}")
    if offset != len(data) or not objects:
        raise ValueError(f"Archive contains no supported native object members: {invocation}")
    return objects


def elf_contents(data, *, dynamic=False):
    """([(name, type, flags)] of the sections, [(name, binding, type, section number)] of the symbols) of a
    relocatable that _validate_native_elf accepted, or with dynamic of a shared library. ValueError for tables that do not hold together."""
    import struct
    wide, endian = data[4] == 2, "<" if data[5] == 1 else ">"
    at, = struct.unpack_from(endian + ("Q" if wide else "I"), data, 40 if wide else 32)
    size, count, names = struct.unpack_from(endian + "HHH", data, 58 if wide else 46)
    row = struct.Struct(endian + ("IIQQQQIIQQ" if wide else "IIIIIIIIII"))
    entry = struct.Struct(endian + ("IBBHQQ" if wide else "IIIBBH"))

    def part(item):
        offset, length = item[4], item[5]
        if offset + length > len(data): raise ValueError("a section ends outside the file")
        return data[offset:offset + length]

    def reader(table):
        """Names may overlap in their table: without a limit a small file could ask for any amount of memory."""
        known, left = {}, 4 * len(table)

        def text(start):
            nonlocal left
            if start not in known:
                end = table.find(b"\0", start)
                if start >= len(table) or end < 0: raise ValueError("a name ends outside its table")
                left -= end - start
                if left < 0: raise ValueError("the names are much longer together than their table")
                known[start] = table[start:end].decode("latin-1")
            return known[start]
        return text

    try:
        first = row.unpack_from(data, at)
        count, names = count or first[5], first[6] if names == 0xffff else names
        rows = [row.unpack_from(data, at + size * index) for index in range(count)]
        text = reader(part(rows[names]))
        sections = [(text(item[0]), item[1], item[2]) for item in rows]
        symbols, tables = [], [item for item in rows if item[1] == (11 if dynamic else 2)]  # SHT_DYNSYM, SHT_SYMTAB
        if len(tables) > 1: raise ValueError("two symbol tables")
        for item in tables:
            text, raw = reader(part(rows[item[6]])), part(item)
            if len(raw) % entry.size: raise ValueError("a symbol table has a broken row")
            for fields in entry.iter_unpack(raw):
                name, info, section = (fields[0], fields[1], fields[3]) if wide else (fields[0], fields[3], fields[5])
                symbols.append((text(name), info >> 4, info & 15, section))
    except (struct.error, IndexError) as error: raise ValueError(f"malformed tables: {error}") from None
    return sections, symbols


def elf_defined(data, *, dynamic=False):
    """The global and weak names that a relocatable, or with dynamic a shared library, defines, in the order of its table."""
    return list(dict.fromkeys(name for name, binding, _, section in elf_contents(data, dynamic=dynamic)[1] if binding and section and name))


def checked_archive(members):
    """An archive of these ELF members with an index made from their own symbols.

    GNU ld follows the index of an archive wherever it points, also into the data of a member. What was checked
    must be what is linked, so nothing but the members is taken from the file that was given."""
    import struct

    def member(name, data, mode=644):
        return f"{name:<16}{0:<12}{0:<6}{0:<6}{mode:<8}{len(data):<10}`\n".encode("ascii") + data + b"\n" * (len(data) & 1)

    parts, defined = [], []
    for number, (name, data) in enumerate(members):
        if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,14}", name) is None: name = f"member{number}.o"
        parts.append(member(name + "/", data))
        defined.append(elf_defined(data))
    names = b"".join(name.encode("latin-1") + b"\0" for found in defined for name in found)
    count = sum(map(len, defined))
    length = 4 + 4 * count + len(names)
    offset, offsets = len(_GNU_AR_MAGIC) + _AR_HEADER_SIZE + length + (length & 1), []
    for found, part in zip(defined, parts):
        offsets += [offset] * len(found)
        offset += len(part)
    if offset >= 1 << 32: raise ValueError("a foreign archive must be smaller than 4 GiB")
    return b"".join((_GNU_AR_MAGIC, member("/", struct.pack(f">I{count}I", count, *offsets) + names, 0), *parts))


def bitcode_identity(path):
    """Producer, target triple and data layout recorded in one LLVM bitcode module."""
    analyzer = shutil.which("llvm-bcanalyzer")
    if analyzer is None:
        raise ValueError("E323: foreign bitcode requires llvm-bcanalyzer on PATH to check the compiler pin")
    done = run([analyzer, "--dump", str(path)], capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise ValueError(f"E321: foreign bitcode is not a readable LLVM module: {path}")
    identity = {}
    for key, record in (("producer", "STRING"), ("target_triple", "TRIPLE"), ("data_layout", "DATALAYOUT")):
        match = re.search(rf"^\s*<{record}\b([^>]*)/>", done.stdout, re.MULTILINE)
        if match is None:
            raise ValueError(f"E321: foreign bitcode has no {record} record: {path}")
        identity[key] = "".join(chr(int(value)) for value in re.findall(r"op\d+=(\d+)", match.group(1)))
    return identity


def compiler_bitcode_identity(compiler):
    """The bitcode identity the build's own Clang produces: the pin."""
    with NamedTemporaryFile(suffix=".bc") as probe:
        run([compiler, "-x", "c", "-emit-llvm", "-c", os.devnull, "-o", probe.name],
            check=True, capture_output=True, text=True, timeout=60)
        return bitcode_identity(probe.name)


def _darwin_bitcode_wrapper(data):
    """Clang for Darwin writes a version-zero LLVM wrapper and zero alignment padding."""
    import struct
    if len(data) < 24 or data[:4] != b"\xde\xc0\x17\x0b":
        return False
    version, offset, size = struct.unpack_from("<III", data, 4)
    end = offset + size
    return (version == 0 and offset == 20 and size >= 4 and size % 4 == 0
            and data[offset:offset + 4] == b"BC\xc0\xde"
            and len(data) == (end + 15) // 16 * 16 and not any(data[end:]))


def foreign_bitcode_inputs(paths, compiler, native_lto):
    """Validate explicit LLVM bitcode modules against the build's Clang.

    Bitcode is trusted input like a foreign object. It is only useful, and
    only stable, when the same LLVM optimises it at link time, so it needs
    --native-lto and must match the compiler's producer, triple and layout.
    """
    import stat
    if not paths:
        return [], None
    if native_lto == "none":
        raise ValueError("E320: --foreign-bitcode requires --native-lto thin or full")
    pin = compiler_bitcode_identity(compiler)
    inputs = []
    for value in paths:
        invocation = Path(value).absolute()
        resolved = invocation.resolve(strict=True)
        if invocation.suffix != ".bc" or not stat.S_ISREG(resolved.stat().st_mode):
            raise ValueError(f"E321: foreign bitcode must be a regular .bc file: {invocation}")
        data = resolved.read_bytes()
        if data[:4] != b"BC\xc0\xde" and not (host_target() == MACHO and _darwin_bitcode_wrapper(data)):
            raise ValueError(f"E321: foreign bitcode is not an LLVM bitcode module: {invocation}")
        identity = bitcode_identity(resolved)
        for key, label in (("producer", "producer"), ("target_triple", "target triple"),
                           ("data_layout", "data layout")):
            if identity[key] != pin[key]:
                raise ValueError(
                    f"E322: foreign bitcode {invocation} has {label} {identity[key]!r} "
                    f"but this build's Clang produces {pin[key]!r}; "
                    "rebuild it with the same Clang version and target")
        # Compare the exact bytes around the analyzer call. The receipt
        # below needs just one digest of that verified snapshot.
        if resolved.read_bytes() != data:
            raise ValueError(f"Foreign object changed while staging: {invocation}")
        inputs.append({"path": str(invocation), "resolved_path": str(resolved),
                       "sha256": sha256(data).hexdigest(), **identity})
    return inputs, pin


def stage_foreign_objects(inputs, staging):
    directory = Path(staging) / "foreign-objects"
    directory.mkdir()
    result = []
    for index, item in enumerate(inputs):
        # The linker recognises bitcode by content; a .o name keeps the
        # compiler driver from recompiling the module before the LTO link.
        suffix = ".bc.o" if "producer" in item else Path(item["path"]).suffix
        destination = directory / f"{index:04d}-{item['sha256']}{suffix}"
        data = Path(item["resolved_path"]).read_bytes()
        if sha256(data).hexdigest() != item["sha256"]:
            raise ValueError(f"Foreign object changed while staging: {item['path']}")
        if suffix == ".a":  # its members were checked when the digest was taken
            members = _validate_native_archive(data, None, item["path"], lambda *_: None)
            if all(member.startswith(b"\x7fELF") for _, member in members): data = checked_archive(members)
        destination.write_bytes(data)
        destination.chmod(0o444)
        result.append(destination)
    return result


def verify_foreign_inputs(inputs):
    for item in inputs:
        if (str(Path(item["path"]).resolve(strict=True)) != item["resolved_path"]
                or digest_file(item["resolved_path"]) != item["sha256"]):
            raise ValueError(f"Foreign object changed during build: {item['path']}")


def _driver_linker_path(executable):
    """Resolve Clang's linker spelling without redirecting an absolute path to PATH."""
    path = Path(executable)
    if not path.is_absolute():
        path = Path(shutil.which(executable) or executable)
    # Clang can omit the implicit .exe even in an absolute -### trace.
    if host_target() == COFF and not path.suffix and not path.is_file():
        path = path.with_suffix(".exe")
    return path


def link_driver_trace(command, *, cwd=None):
    """Ask the driver for the jobs of this exact link, including the output path."""
    return run([*command, "-###"], cwd=cwd, check=True, capture_output=True, text=True, timeout=60).stderr


def link_tool_identity(command, *, cwd=None, trace=None):
    """Resolve and read the selected linker after the link, even when its query ran in parallel."""
    if trace is None: trace = link_driver_trace(command, cwd=cwd)
    for line in reversed(trace.splitlines()):
        if not line.lstrip().startswith('"'):
            continue
        executable = _trace_words(line)[0]
        selected = _driver_linker_path(executable)
        resolved = selected.resolve(strict=True)
        return {"path": str(selected), "resolved_path": str(resolved), "binary": digest_file(resolved)}
    raise ValueError("Native compiler did not identify its linker")
