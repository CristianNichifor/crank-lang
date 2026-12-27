"""IR-only edits must release removed functions even after C emission."""
import gc
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from weakref import ref

from crank_lang.incremental import module_c
from tools.bench.module_edit import ModuleEditSession


class ModuleEditRetentionTests(unittest.TestCase):
    def test_lower_releases_old_function_nodes_without_losing_live_hits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            main = root / "main.crk"
            (root / "worker.crk").write_text("pub fn value() -> i32 { return 7 }\n")
            (root / "extra.crk").write_text("pub fn delta() -> i32 { return 1 }\n")
            original = "import worker.{value}\nimport extra.{delta}\nfn main() { print(value() + delta()) }\n"
            main.write_text(original)
            session = ModuleEditSession()
            self.addCleanup(session.close)
            first = session.compile(main)
            prior_main = ref(first.ir.functions["main"])
            del first

            main.write_text(original.replace(" + ", " - "))
            with patch("tools.bench.module_edit.deepcopy", side_effect=RuntimeError("copy failed")):
                with self.assertRaisesRegex(RuntimeError, "copy failed"):
                    session.lower(main, owned_ir=True)
            self.assertIn(id(prior_main()), session.published()[2].digests)
            session.verify_ir(session.lower(main, owned_ir=True))
            gc.collect()
            self.assertIsNone(prior_main())
            edited = session.compile(main)
            self.assertGreater(edited.body_hits, 0)
            self.assertIsNone(module_c.difference(edited, module_c.clean(session.published()[0])))
            retired = ref(next(fn for name, fn in edited.ir.functions.items() if name.endswith("__delta")))
            del edited

            main.write_text("import worker.{value}\nfn main() { print(value()) }\n")
            session.verify_ir(session.lower(main))
            gc.collect()
            self.assertIsNone(retired())
            repaired = session.emit(main)
            self.assertIsNone(module_c.difference(repaired, module_c.clean(session.published()[0])))

            main.write_text(original)
            restored = session.compile(main)
            session.verify_ir(restored.ir)
            self.assertIsNone(module_c.difference(restored, module_c.clean(session.published()[0])))
