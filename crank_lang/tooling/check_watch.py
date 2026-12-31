"""crank check --watch: check, wait until a file that the check depends on changes, and check again.

Each round is the command `crank check` itself, run in this process on the same words, so its answer cannot
differ from the one of a new process by its form. Only the source of its results is another: a ModuleStore in
memory in place of the files of --cache on. When the store cannot answer, the round runs the ordinary check.

What to watch comes from the check: target_files.asked() is called with every file and folder that an answer
depends on, also with one that does not exist. The files are polled, since no notification of the standard
library works on every system. An answer is held back until the files it was made from are seen unchanged.
"""
from contextlib import redirect_stderr, redirect_stdout
import gc
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import select
from stat import S_IFMT, S_ISDIR, S_ISREG
import sys
import time

from crank_lang.frontend import frontend, target_files
from crank_lang.incremental.module_faults import FaultStore
from crank_lang.incremental.module_store import WholeProgram
from crank_lang.incremental.program_join import session_request

POLL = 0.05      # seconds between two looks at the files after a change
IDLE = 0.2       # and when nothing has changed for a while
BUSY_POLLS = 600  # looks before the pace is that of IDLE
SWEEP = 25       # every so many looks, files are read even when their size and times are as before
SETTLE = 0.02    # seconds in which a changed file must stay as it is before it is checked
GONE = 10        # so many times SETTLE for a file that is gone or empty: a save may be between two steps
SETTLES = 150    # looks after which files that keep changing are checked as they are
RETRIES = 3      # checks of one round whose files changed meanwhile, before an answer is given all the same
UNKNOWN_STAMP = object()  # None already names a path that does not exist


class Closed(Exception):
    """Nobody reads the output any more."""


def stamp(path):
    """What the file system says about a path without reading it, or None when there is nothing."""
    try: found = os.stat(path)
    except (OSError, ValueError):
        # A dangling crank.toml is an invalid manifest, unlike a missing
        # leaf. Notice both its creation and removal while watching.
        if os.path.basename(path) != "crank.toml": return None
        try: found = os.lstat(path)
        except (OSError, ValueError): return None
    return found.st_mode, found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns


def content(path, seen):
    """What a check can see of a path with this stamp."""
    if seen is None: return None
    try:
        if S_ISDIR(seen[0]):
            # nearest_config refuses another spelling of crank.toml; crank.toml itself is watched as a file.
            # Retargeting a collection directory link can change the graph
            # even when both directories have the same manifest spelling.
            return "folder", os.path.realpath(path), tuple(sorted(name for name in os.listdir(path) if name != "crank.toml" and name.lower() == "crank.toml"))
        if not S_ISREG(seen[0]): return "other", S_IFMT(seen[0])
        # The place matters too: a link to an equal file elsewhere gives other imports.
        with open(path, "rb") as stream: return "file", os.path.realpath(path), sha256(stream.read()).digest()
    except OSError as error: return "unreadable", error.errno


class Files:
    """The files and folders that the last check asked for, as they were when it first asked."""

    def __init__(self):
        self.held, self.before = {}, {}  # path -> (stamp, content)
        self.any_save = False  # whether a file that was saved again with the same content counts as changed

    def forget(self, paths):
        """Read these again when they are asked for, whatever their stamps say."""
        for path in paths: self.held.pop(path, None)

    def __enter__(self):
        """Note what the check inside the block asks for."""
        self.before, self.held = self.held, {}
        target_files.ASKED[0] = self.note
        return self

    def __exit__(self, *_):
        target_files.ASKED[0] = None
        self.before = {}

    def note(self, path):
        path = str(path)
        if path in self.held: return
        seen, known = stamp(path), self.before.get(path)
        self.held[path] = known if known is not None and known[0] == seen else (seen, self.observe(path, seen))

    def observe(self, path, seen):
        """First observation only. Validation and polling always use content directly."""
        return content(path, seen)

    def doubt(self):
        """Take each file for changed that was written since it was noted, also when it holds again what it held:
        the check may have read it in between."""
        for path, (seen, held) in self.held.items():
            if held is not None and held[0] == "file" and stamp(path) != seen: self.held[path] = UNKNOWN_STAMP, ("unknown",)

    def changed(self, read=False, *, verify=(), during=False):
        """Return the stamp and content of changed paths. Reread verify paths even at equal stamps, or all paths with read."""
        found = {}
        for path, held in self.held.items():
            seen = stamp(path)
            if during and seen != held[0] and held[1] is not None and held[1][0] == "file":
                # Native builds can check the stamp and verify the bytes in
                # one pass. Keep the doubt across polls even on a reversal.
                self.held[path] = held = UNKNOWN_STAMP, ("unknown",)
            if seen == held[0] and (seen is None or not read and path not in verify): continue
            now = seen, content(path, seen)
            if now[1] != held[1] or self.any_save and seen != held[0] and now[1][0] == "file": found[path] = now
            elif seen != held[0]: self.held[path] = now
        return found


def _unfinished(states):
    return any(seen is None or S_ISREG(seen[0]) and seen[3] == 0 for seen, _ in states)


def _same_edit(last, now):
    # Replacing a complete file with identical bytes at the same resolved
    # location need not restart the timer. Keep the longer wait for empty
    # files and the usual stamp comparison for directories and the driver.
    if last.keys() != now.keys(): return False
    for path, state in now.items():
        previous = last[path]
        if previous == state: continue
        seen, value = state
        if not (value and value[0] == "file" and value == previous[1] and seen[3] and previous[0][3]):
            return False
    return True


class Watch:
    """check(stored) -> (status, output, errors) is one ordinary check. sleep and closed can be replaced by a test."""

    files_type = Files

    def __init__(self, check, publish, *, sleep=time.sleep, closed=lambda: False):
        self.check, self.publish, self.sleep, self.closed = check, publish, sleep, closed
        self.files, self.store = self.files_type(), None

    def stored(self, file):
        """(Checked, the store) of a program; (None, the store) when the ordinary check must answer."""
        entry, store = Path(file).resolve(), self.store
        if store is None or store.entry != entry or store.crowded():
            store = self.store = FaultStore(entry)
        try: found = store.check_resident()
        except WholeProgram: return None, store
        return None if found.warnings is None else found, store

    def settle(self, read=False, *, last=None):
        """Wait until the changed files stay as they are; the paths that then differ from what was checked."""
        if last is None: last = self.files.changed(read)
        quiet = 0
        for _ in range(SETTLES):
            if not last: break
            self.sleep(SETTLE)
            if self.closed(): raise Closed
            # A second atomic replacement can reuse the original stamp.
            # Verify paths already observed changing even on a cheap poll.
            now = self.files.changed(read, verify=last)
            stable = now == last if self.files.any_save else _same_edit(last, now)
            quiet = quiet + 1 if stable else 0
            last = now
            if quiet >= (GONE if _unfinished(now.values()) else 1): break
        return set(last)

    def wait(self):
        """Return the paths that changed, once some did."""
        looks = 0
        while True:
            self.sleep(POLL if looks < BUSY_POLLS else IDLE)
            if self.closed(): raise Closed
            looks += 1
            read = looks % SWEEP == 0
            if not (moved := self.files.changed(read)): continue
            # Renaming crank.toml to Crank.toml changes its folder. Where case does not matter, the file
            # keeps its stamp, and only reading it shows the new name in the same answer.
            # Reuse the triggering poll as the first observation only
            # when it already used the read mode required for settling.
            if not read and any(seen is not None and S_ISDIR(seen[0]) for seen, _ in moved.values()):
                read, moved = True, None
            if found := self.settle(read, last=moved): return found

    def changed_during_round(self, *, read=False):
        self.files.doubt()
        return self.files.changed(read)

    def round(self, number, changed):
        with session_request():
            for _ in range(RETRIES):
                if self.closed(): raise Closed
                _as_a_new_process()
                self.files.forget(changed)
                with self.files: answer = self.check(self.stored)
                if self.closed(): raise Closed
                # A repair can land while a diagnostic is being prepared.
                # Check the bytes before reporting failure even on coarse clocks.
                moved = self.changed_during_round(read=bool(answer[0]))
                if not moved: break
                # Files changed under the check, so it may have seen half of an edit.
                # A save can switch targets or collections in several steps.
                # Keep later edits even if the retry no longer asks for those paths.
                changed = changed | moved.keys() | self.settle()
            self.publish(number, sorted({os.path.realpath(path) for path in changed}) if number > 1 else [], len(self.files.held), *answer)
        gc.collect()  # the answer is given, and what the check left in cycles is not to add up

    def run(self):
        number, changed = 1, set()
        while True:
            self.round(number, changed)
            changed = self.wait()
            number += 1


def _as_a_new_process():
    """What the parser keeps for a whole process starts again."""
    for flag in (frontend._TASK_FORMS_PARSED, frontend._ERROR_TEXT_PARSED, frontend._ERROR_INCLUDE_PARSED, frontend._ESCAPING_PARSED): flag[0] = False
    frontend._under_core.cache_clear()


def captured(command, words):
    """check for Watch: the command main of crank.py on these words, with what it prints kept."""
    def check(stored):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors): status = command(words, stored)
        return status, output.getvalue(), errors.getvalue()
    return check


def publish_json(number, changed, watched, status, output, errors):
    sys.stderr.write(errors)
    sys.stdout.write(json.dumps({**json.loads(output), "round": number, "changed": changed}) + "\n")
    sys.stdout.flush()


def publish_text(number, changed, watched, status, output, errors):
    here = os.path.join(os.path.realpath(os.curdir), "")
    names = ", ".join(path.removeprefix(here) for path in changed)
    sys.stdout.write(f"== round {number}{': ' + names + ' changed' if names else ''}\n{output}")
    sys.stdout.flush()
    sys.stderr.write(errors)
    sys.stderr.flush()
    sys.stdout.write(f"== round {number}: {'failed' if status else 'ok'}, watching {watched} paths\n")
    sys.stdout.flush()


def output_closed():
    """A function that says whether the reader of standard output is gone, where the system can tell."""
    try:
        poller = select.poll()
        # macOS reports a hangup of this end only to a caller who also asks whether it can write.
        poller.register(sys.stdout.fileno(), select.POLLOUT)
    except (AttributeError, OSError, ValueError): return lambda: False
    return lambda: any(event & ~select.POLLOUT for _, event in poller.poll(0))


def watch(command, words, as_json):
    """Run crank check --watch until Ctrl-C or until nobody reads the output."""
    return stay(Watch(captured(command, words), publish_json if as_json else publish_text, closed=output_closed()))


def stay(watch):
    """Run a watch to its end, and return the status of the command."""
    try: watch.run()
    except KeyboardInterrupt: return 130
    except (Closed, BrokenPipeError):
        # Python flushes both streams at exit, and must not find the closed pipe there.
        null = os.open(os.devnull, os.O_WRONLY)
        for stream in (sys.stdout, sys.stderr):
            try: os.dup2(null, stream.fileno())
            except (OSError, ValueError): pass
        return 0
