"""Compare the raw stdout of an ordinary crank run against an explicit baseline."""
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile


def _check(path, kind):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not kind(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"refusing linked or unexpected snapshot path {path}")
    return True


def _compare(path, actual):
    with path.open("rb") as baseline:
        offset = 0
        while True:
            left, right = baseline.read(65536), actual.read(65536)
            if left != right:
                index = next((i for i, pair in enumerate(zip(left, right)) if pair[0] != pair[1]),
                             min(len(left), len(right)))
                raise ValueError(f"{path} differs at byte {offset + index} (zero-based)")
            if not left:
                break
            offset += len(left)


def snapshot(args, program_args):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", args.name) or re.fullmatch(
            r"con|aux|nul|prn|(?:com|lpt)[0-9]", args.name):
        raise ValueError("use a portable snapshot name with lowercase letters, digits, '-' or '_'")
    source = Path(args.file).absolute()
    folder = source.parent.resolve() / "snapshots"
    path = folder / (args.name + ".snap")
    command = [sys.executable, Path(__file__).resolve().parents[2] / "crank",
               "run", source, "--backend", args.backend]
    if args.memory_limit is not None:
        command.extend(["--memory-limit", str(args.memory_limit)])
    if program_args:
        command.extend(["--", *program_args])

    exists = _check(folder, stat.S_ISDIR) and _check(path, stat.S_ISREG)
    if not exists and not args.update:
        raise ValueError(f"missing {path}, use --update to record it")
    with tempfile.TemporaryFile() as output:
        status = subprocess.run(command, stdout=output).returncode
        if status:
            raise ValueError(f"snapshot run exited with status {status}")
        output.seek(0)
        # Recheck after program execution, before reading or publishing.
        if not _check(folder, stat.S_ISDIR) and args.update:
            folder.mkdir()
        _check(path, stat.S_ISREG)
        if args.update:
            with tempfile.TemporaryDirectory(dir=folder) as temp:
                staged = Path(temp) / "output"
                with staged.open("xb") as target:
                    shutil.copyfileobj(output, target)
                os.replace(staged, path)
        else:
            _compare(path, output)
    print("updated" if args.update else "matched", path)
    return 0
