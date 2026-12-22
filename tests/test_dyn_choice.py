"""A result may refer to either caller record even after forwarding."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, verification

SOURCE = Path(__file__).parent / "pass" / "dyn-choice.crk"


class DynChoiceTests(unittest.TestCase):
    def reject(self, text, expected):
        with TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(text)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                self.assertEqual(diagnostics[0].code, expected, diagnostics)
            else:
                with self.assertRaises(Fault) as failed:
                    lower(checker)
                self.assertEqual(failed.exception.diagnostic.code, expected)

    def test_both_lenders_outlive_forwarding_and_defer(self):
        for write in ("a.value += 1", "b.right += 1"):
            with self.subTest(write=write):
                self.reject(SOURCE.read_text().replace("let result =", write + " let result ="), "E172")
                self.reject(SOURCE.read_text().replace("a.value += 1", "defer check(z) " + write)
                            + "\nfn check(v: ref dyn Read) { print(Read.get(v)) }\n", "E172")

    def test_unselected_lender_must_still_be_stable(self):
        self.reject(SOURCE.read_text().replace("choose(flag, a, b)", "choose(true, Counter { value: 3 }, b)"), "E171")
        self.reject(SOURCE.read_text().replace("if use_pair {", "if use_pair { let b = Pair { left: 1, right: 2 }"), "E713")

    def test_replay_requires_each_root_independently(self):
        for binding in ("x", "z"):
            for lender in ("a", "b"):
                with self.subTest(binding=binding, lender=lender), verification("native"):
                    ir = lower(compile_path(SOURCE)[1])
                    names = {n.value: n.attrs["binding"] for n in ir.functions["run"].children
                             if n.kind == "bind"}
                    origins = ir.binding_info[names[binding]]["origins"]
                    self.assertEqual(origins, {names["a"], names["b"]})
                    origins.remove(names[lender])
                    with self.assertRaisesRegex(IRInvariantError, "lender"):
                        concrete_calls(ir, "replay")
