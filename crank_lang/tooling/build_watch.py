"""crank build --watch: build the native program, wait until a file that it was made from changes, and build again.

The watch is that of crank check --watch (check_watch.py): each round is the command itself, run in this process on
the same words. It compiles the whole program: nothing that an earlier round found out about the sources is used.
Only Clang's objects and the link are taken from the last build, by the content keys of every crank build.

The files of a build appear in the output folder together, when all of them are made from files that are still
as they were read. Until then, and after a build that fails, those of the last good one stay.
"""
import os
from pathlib import Path
import subprocess
import sys

from crank_lang.frontend.target_files import asked
from crank_lang.tooling.check_watch import Watch, captured, output_closed, publish_text, stay


def refusal(args):
    """Why --watch cannot take these options, or None. It makes one thing, a hosted native program, over and over."""
    if args.target not in (None, "native"): return f"--watch builds a native program: leave out --target {args.target}"
    if args.native_artifact not in (None, "exe"): return f"--watch builds a native program: leave out --native-artifact {args.native_artifact}"
    if args.emit: return "--watch builds a native program: leave out --emit c"
    if (args.wasm_backend != "clang" or args.wasi or args.wasi_socket or args.component or args.dwarf or args.line_table or args.reuse_direct
            or args.wasm_memory_pages is not None or args.wasm_fuse_try_push is not None):
        return "--watch builds a native program: leave out the options for Wasm"
    if args.profile == "freestanding": return "--watch builds a hosted program: leave out --profile freestanding"
    if args.cache != "off": return "--watch builds after each change; leave out --cache"
    if args.reproduce_check: return "--watch builds each state of the files once: run --reproduce-check without it"
    return None


class Rounds(Watch):
    """What a round of crank build --watch asks of the watch around it: crank.py calls it stored."""

    def __init__(self, check, publish, **options):
        super().__init__(check, publish, **options)
        self.headers = {}  # foreign headers -> what they include, as last known

    stored = property(lambda self: self)  # Watch.round hands it to the command

    def note_inputs(self, args):
        """The files beside the sources that this build reads. Called at the start of each round."""
        self.files.any_save = False
        for path in (*args.foreign_object, *args.foreign_bitcode, *args.foreign_header, *self._included(args.foreign_header)): asked(os.path.abspath(path))
        if args.profile == "freestanding": raise ValueError("--watch builds a hosted program, and crank.toml asks for the profile freestanding")

    def _included(self, headers):
        """What the headers include, system headers left out. While Clang cannot tell, what it said last."""
        if not headers: return ()
        from crank_lang.backends.c.native_build import rule_prerequisites
        key, text = tuple(headers), "".join(f'#include "{Path(header).resolve()}"\n' for header in headers)
        try:
            # -MG: a header that does not exist yet is named and is no error.
            rule = subprocess.run(["clang", "-x", "c", "-std=c11", "-MM", "-MG", "-MT", "native", "-"], input=text,
                                  capture_output=True, text=True, timeout=60)
            if rule.returncode == 0: self.headers[key] = rule_prerequisites(rule.stdout, ["-"])
        except (OSError, subprocess.TimeoutExpired): pass
        return self.headers.get(key, ())

    def install(self, staged, output):
        """Move the files of a complete build into output; backend.build() calls it."""
        from crank_lang.backends.c.native_build import host_target
        from crank_lang.backends.shared.resource_profile import PROFILE_ARTIFACT
        self.files.doubt()
        if self.files.changed():  # then round() starts again
            raise ValueError("A file changed while the program was compiled")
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


def watch(command, words):
    """Run crank build --watch until Ctrl-C or until nobody reads the output."""
    return stay(Rounds(captured(command, words), publish_text, closed=output_closed()))
