"""Private two-thread guarded-read build of a hosted Crank executable."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]


def main(entry, output):
    sys.path.insert(0, str(ROOT))
    try:
        from crank_lang.backends.c.backend import build
        from crank_lang.frontend.frontend import Fault
        from crank_lang.frontend.modules import compile_path

        _, checker, diagnostics, sources = compile_path(entry, target='native')
        if diagnostics:
            for diagnostic in diagnostics:
                print(diagnostic.render(entry.read_text(), str(entry)), file=sys.stderr)
            return 1
        checker.include_tests = False
        try:
            build(checker, output, target='native', native_artifact='exe', optimize=True,
                  native_lto='auto', source_inputs=sources, experimental_file_threads=2)
        except Fault as error:
            print(error.diagnostic.render(entry.read_text(), str(entry)), file=sys.stderr)
            return 1
        return 0
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        sys.path.pop(0)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: python3 benchmarks/paired-file-read/build.py ENTRY.crk OUTPUT')
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
