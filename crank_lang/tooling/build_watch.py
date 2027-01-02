"""crank build --watch: build a native program or shared library, wait until a file that it was made from changes, and build again.

The watch is that of crank check --watch (check_watch.py): each round runs the command on the same words.
The fresh compiler checks and lowers the whole program. The optional incremental compiler keeps checked
and lowered modules and can also keep emitted function text. Both use the native object and link cache.

The files of a build appear in the output folder together, when all of them are made from files that are still
as they were read. Until then, and after a build that fails, those of the last good one stay.
"""
from hashlib import sha256
from io import BytesIO, TextIOWrapper
import os
from pathlib import Path
import shutil
from stat import S_ISREG
import subprocess
import sys

from crank_lang.backends.c import runtime_files
from crank_lang.frontend.c_inputs import INPUTS_FILE
from crank_lang.frontend.lockfile import LOCK_FILE
from crank_lang.frontend.modules import CONFIG_FILE
from crank_lang.frontend.target_files import asked
from crank_lang.tooling import check_watch
from crank_lang.tooling.check_watch import Files, UNKNOWN_STAMP, Watch, captured, content, output_closed, publish_text, stamp, stay


def refusal(args, *, incremental=False):
    """Why --watch cannot take these options, or None."""
    if args.target not in (None, "native"): return f"--watch builds a native program: leave out --target {args.target}"
    if args.native_artifact == "shared":
        if not incremental or sys.platform != "linux":
            return "--watch requires Linux and --watch-compiler incremental for libraries, or leave out --native-artifact shared"
        if args.profile not in (None, "hosted") or args.memory_limit is not None:
            return "--watch builds hosted shared libraries only: leave out the profile and memory limit"
    elif args.native_artifact not in (None, "exe"):
        return f"--watch builds a native program: leave out --native-artifact {args.native_artifact}"
    if args.emit: return "--watch builds a native program: leave out --emit c"
    if (args.wasm_backend != "clang" or args.wasi or args.wasi_socket or args.component or args.dwarf or args.line_table or args.reuse_direct
            or args.wasm_memory_pages is not None or args.wasm_fuse_try_push is not None):
        return "--watch builds a native program: leave out the options for Wasm"
    if args.profile == "freestanding": return "--watch builds a hosted program: leave out --profile freestanding"
    if args.cache != "off": return "--watch builds after each change; leave out --cache"
    if args.reproduce_check: return "--watch builds each state of the files once: run --reproduce-check without it"
    return None


def _compiler():
    # Match the backend's driver search, including recovery when none was
    # found. Even a full sweep must not read a large executable on each poll.
    path = shutil.which("clang")
    if path is None: return None
    return path, os.path.realpath(path), stamp(path)


class BuildFiles(Files):
    """The driver is a search result, separate from the source files."""

    compiler = None
    pending = None
    rejected = None

    def __init__(self):
        super().__init__()
        self.runtime, self.manifests = set(), set()

    def note(self, path):
        # Even when lowering falls back, a changed manifest can select
        # different dependencies or options. Remember it on cache hits too.
        if os.path.basename(path) in (CONFIG_FILE, LOCK_FILE, INPUTS_FILE):
            self.manifests.add(str(path))
        super().note(path)

    def observe(self, path, seen):
        # The module store will read and hash each selected source even at
        # equal stamps. Avoid a read here when the name is already canonical.
        # Keep the original observation for aliases and non-source inputs.
        if (self.pending is not None and seen is not None and S_ISREG(seen[0])
                and path.endswith(".crk") and os.path.realpath(path) == path):
            self.pending.append(path)
            return None
        return super().observe(path, seen)

    def finish_sources(self, digests):
        # An unsuccessful join falls back to the ordinary compiler. Take
        # observations before it starts, including unselected candidate files.
        pending, self.pending = self.pending, None
        for path in pending:
            if path not in digests:
                seen, _ = self.held[path]
                self.held[path] = seen, super().observe(path, seen)
        # Compare with what the store consumed, including when a previous
        # round had identical stamps but different bytes.
        for path, digest in digests.items():
            seen, _ = self.held[path]
            self.held[path] = seen or UNKNOWN_STAMP, ("file", path, bytes.fromhex(digest.removeprefix("sha256:")))

    def __enter__(self):
        self.rejected = None
        self.compiler = _compiler()
        self.runtime.clear()
        self.manifests.clear()
        self.token = runtime_files.reader.set(self.read_runtime)
        return super().__enter__()

    def __exit__(self, *errors):
        runtime_files.reader.reset(self.token)
        super().__exit__(*errors)

    def read_runtime(self, path):
        # Record the exact bytes that go into the program. A second read
        # before or after emission can miss a temporary replacement.
        key = str(path)
        self.runtime.add(key)
        seen = check_watch.stamp(path)
        try:
            raw = path.read_bytes()
        except OSError as error:
            # Use the same state as polling for absent paths and directories.
            # A regular file that became readable again must trigger a retry.
            state = content(key, seen)
            if state is not None and state[0] == "file": state = "unreadable", error.errno
            self.held[key] = seen, state
            raise
        if seen is None: seen = UNKNOWN_STAMP
        state = "file", os.path.realpath(key), sha256(raw).digest()
        if key in self.held and self.held[key][1] != state:
            # One build consumed two versions. Neither can certify it.
            self.held[key] = UNKNOWN_STAMP, ("unknown",)
        else:
            self.held[key] = seen, state
        with TextIOWrapper(BytesIO(raw)) as stream:
            return stream.read()

    def changed(self, read=False, *, verify=(), during=False):
        found = super().changed(read, verify=verify, during=during)
        current = _compiler()
        if current != self.compiler:
            path = (current or self.compiler)[0]
            found[path] = (current[2] if current else None, ("compiler", current))
        # An install already refused to publish. A reversal before the
        # final check must still retry this attempt. Polls during settling
        # only need the current state, and the next attempt starts clean.
        if during and self.rejected: return self.rejected | found
        return found


class Rounds(Watch):
    """What a round of crank build --watch asks of the watch around it: crank.py calls it stored."""

    files_type = BuildFiles

    def __init__(self, check, publish, *, incremental=False, **options):
        super().__init__(check, publish, **options)
        self.incremental = incremental
        self._previous_store = None  # one other resolved entry, never a second configuration of this entry
        self.used_incremental = False
        self.foreign_inputs = False
        self.shared = False
        self.shared_outputs = {}  # paths and stamps from the last successful publication
        self.library_paths = {}  # driver filename -> last selected path, even across a failed lookup
        self.headers = {}  # foreign headers -> what they include, as last known

    stored = property(lambda self: self)  # Watch.round hands it to the command

    def note_inputs(self, args):
        """The files beside the sources that this build reads. Called at the start of each round."""
        self.used_incremental = False
        self.files.any_save = False
        self.shared = getattr(args, "native_artifact", None) == "shared"
        # Project defaults can change between saves, after CLI validation.
        if self.shared and (args.profile != "hosted" or args.memory_limit is not None):
            raise ValueError("--watch builds shared libraries only under the hosted profile without a memory limit")
        inputs = (*args.foreign_object, *args.foreign_bitcode, *args.foreign_header, *self._included(args.foreign_header))
        self.foreign_inputs = bool(inputs or args.link_library)
        # Match the backend's spelling. In link/../file, .. applies to the
        # directory the link selects, which may change between builds.
        for path in inputs: asked(Path(path).absolute())
        if args.profile == "freestanding": raise ValueError("--watch builds a hosted program, and crank.toml asks for the profile freestanding")

    def lowered(self, args, compiler_jobs):
        """Joined IR of this save, or None to have the ordinary build check and lower it."""
        if not self.incremental: return None
        # --check-items runs separately on the current source_inputs after
        # either lowering path, before any artifact is staged.
        if (sys.platform != "linux" or args.profile != "hosted" or args.memory_limit is not None
                or args.strict_unsafe or args.verify_ir
                or args.borrowed_dispatch or args.parallel_file_reads or args.parallel_file_writes
                or args.parallel_io or args.file_read_deadlines or args.no_trap or compiler_jobs != 1):
            self.store = self._previous_store = None
            return None

        from crank_lang.incremental import module_c, program_join
        from crank_lang.incremental.module_store import ModuleStore, WholeProgram
        from crank_lang.tooling.watch_linked import accepts_linked, linked_imports

        entry = Path(args.file).resolve()
        imports = linked_imports(args)
        # A project can switch [build].entry between saves. Keep at most
        # two independent stores. Only the current one supplies the backend,
        # and even a return to a previous entry runs discovery and validation.
        if self.store is None or self.store.entry != entry:
            if self._previous_store is not None and self._previous_store.entry == entry:
                self.store, self._previous_store = self._previous_store, self.store
            elif self.store is not None:
                self._previous_store, self.store = self.store, None
        store = self.store
        if (store is None or store.explicit_provider != imports
                or store.library_name != args.library_name or store.crowded()):
            store = ModuleStore(entry)
            # Trap hooks and error names participate in checking even if the files have not changed.
            store.library_name = args.library_name
            # A provider may only become known after discovery has
            # checked every reached manifest against the lock.
            store.entry_exports = store.scalar_imports = store.slice_imports = True
            store.record_imports = store.dependency_imports = store.dependency_records = store.manifest_inputs = True
            store.explicit_provider = imports
            self.store = module_c.keep(program_join.keep(store, include_tests=False))
        self.files.pending = []
        digests = {}
        try:
            checked = program_join.check_program(store)
            if not accepts_linked(args, store): raise WholeProgram("C interface")
            ir = program_join.lowered_program(store)
            if not self.shared and ir is not None and ir.exports and "main" not in ir.functions: ir = None
            if ir is not None: digests = store.digests
        except (WholeProgram, OSError, UnicodeError):
            ir = None
        finally:
            self.files.finish_sources(digests)
        if ir is None:
            self.store = None
            return None
        store.keep_reached()
        ir.warnings = checked.warnings
        ir.source_inputs = {str(path): text for path, text in store.sources.items()}
        ir.source_byte_digests = store.digests
        ir.lock_sha256 = store.lock_sha256
        self.used_incremental = True
        return ir

    def changed_during_round(self, *, read=False):
        # Even when lowering falls back, an equal stamp can still
        # hide a replacement between staging a link input and publication.
        return self.files.changed(read=read or self.used_incremental or self.foreign_inputs,
                                  verify=self.files.runtime | self.files.manifests, during=True)

    def _included(self, headers):
        """What the headers include, system headers left out. While Clang cannot tell, what it said last."""
        if not headers: return ()
        from crank_lang.backends.c.native_build import rule_prerequisites
        key, text = tuple(headers), "".join(f'#include "{Path(header).resolve()}"\n' for header in headers)
        try:
            # -MG: a header that does not exist yet is named and is no error.
            rule = subprocess.run(["clang", "-x", "c", "-std=c11", "-MM", "-MG", "-MT", "native", "-"], input=text,
                                  capture_output=True, text=True, timeout=60)
            if rule.stdout.startswith("native:"):
                paths = {Path(name) for name in rule_prerequisites(rule.stdout, ["-"])}
                # -MG leaves missing includes as written. The flat rule does
                # not name the including header, so watch for a repair beside
                # each possible parent until Clang gives us the selected path.
                folders = {path.parent for path in paths if path.is_absolute()}
                relative = {path for path in paths if not path.is_absolute()}
                paths.update(folder / name for folder in folders for name in relative)
                # A preprocessing error can still produce a partial rule.
                if rule.returncode: paths.update(self.headers.get(key, ()))
                self.headers[key] = sorted(paths)
        except (OSError, subprocess.TimeoutExpired): pass
        return self.headers.get(key, ())

    def install(self, staged, output):
        """Move the files of a complete build into output; backend.build() calls it."""
        from crank_lang.backends.c.native_build import host_target
        from crank_lang.backends.shared.resource_profile import PROFILE_ARTIFACT
        if moved := self.changed_during_round():
            self.files.rejected = moved
            raise ValueError("A file changed while the program was compiled")
        if self.shared:
            from crank_lang.tooling.watch_shared import install
            installed = install(staged, output, self.shared_outputs)
            self.shared_outputs = {path: stamp(path) for path in installed}
            return installed
        # The program first: when it cannot be replaced, everything else stays that of the last build too.
        for path in sorted(staged, key=lambda path: path.name != host_target().program_name):
            try: path.replace(output / path.name)
            except PermissionError as error:
                if sys.platform != "win32": raise
                self.files.any_save = True
                raise ValueError(f"{output / path.name} is in use, and Windows does not replace a program that runs. "
                                 "It is still that of the last build: end it and save a file again") from error
        (output / PROFILE_ARTIFACT).unlink(missing_ok=True)  # of an earlier build under another profile
        return [output / path.name for path in staged]


def watch(command, words, *, incremental=False):
    """Run crank build --watch until Ctrl-C or until nobody reads the output."""
    return stay(Rounds(captured(command, words), publish_text, incremental=incremental, closed=output_closed()))
