"""Labelled break and continue in emitted C: goto only where a labelled jump needs one."""
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.c.backend import CBackend
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
NESTED = """fn scan(values: []i32) -> i32 {
    mut total = 0
    LABEL for a in values {
        for b in values {
            if b > a { continue OUTER }
            if a == 9 { break OUTER }
            total += b
        }
    }
    return total
}
fn main() {}
"""


def emitted_c(source):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
        assert not diagnostics, diagnostics
        return CBackend(lower(checker)).generate()[0]


# A jump, the macro that jumps, or a label on a line of its own.
JUMP = re.compile(r"\bgoto\b|\bUNI_LEAVE\b|^\s*(?!default\b)\w+\s*:", re.M)


def without_macros(source):
    """The C text without #define lines: the runtime defines a macro that jumps, for other functions."""
    return re.sub(r"^#define (?:.*\\\n)*.*\n", "", source, flags=re.M)


class LabelledLoopEmissionTests(unittest.TestCase):
    def test_outer_jumps_use_goto_labels(self):
        source = emitted_c(NESTED.replace("LABEL", "outer:").replace("OUTER", "outer"))
        self.assertEqual(len(re.findall(r"goto u_loop_continue_\d+;", source)), 1)
        self.assertEqual(len(re.findall(r"goto u_loop_break_\d+;", source)), 1)
        self.assertEqual(len(re.findall(r"u_loop_(?:break|continue)_\d+: ;", source)), 2)

    def test_unlabelled_loops_emit_no_labels(self):
        self.assertEqual(JUMP.findall(without_macros(emitted_c(NESTED.replace("LABEL ", "").replace(" OUTER", "")))), [])

    def test_a_jump_in_generated_code_is_found(self):
        labelled = emitted_c(NESTED.replace("LABEL", "outer:").replace("OUTER", "outer"))
        self.assertEqual(JUMP.findall(without_macros(labelled)).count("goto"), 2)
        macro = "#define UNI_LEAVE(label, x) do { \\\n    goto label; } while (0)\n"
        self.assertEqual(JUMP.findall(without_macros(macro + "    UNI_LEAVE(end, 1);\n    end: ;\n")), ["UNI_LEAVE", "    end:"])


if __name__ == "__main__":
    unittest.main()
