"""Foreign header discovery and recovery without running a native build."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from crank_lang.tooling.build_watch import Rounds


class HeaderWatchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.outer = root / "outer.h"
        self.inner = root / "sub dir/inner.h"
        self.inner.parent.mkdir()
        self.outer.write_text('#include "sub dir/inner.h"\n')
        self.inner.write_text('#include "detail.h"\n')
        self.detail = self.inner.with_name("detail.h")
        self.args = SimpleNamespace(foreign_object=[], foreign_bitcode=[], foreign_header=[self.outer],
                                    link_library=[], profile="hosted")
        self.watch = Rounds(None, None, incremental=True)

    def scan(self, *paths, status=0):
        names = [Path(path).as_posix().replace(" ", "\\ ").replace("#", "\\#").replace("$", "$$") for path in paths]
        rule = SimpleNamespace(returncode=status, stdout="native: " + " ".join(names) + "\n")
        with mock.patch("crank_lang.tooling.build_watch.subprocess.run", return_value=rule), self.watch.files:
            self.watch.note_inputs(self.args)
        self.assertFalse(self.watch.changed_during_round())

    def test_create_remove_and_restore_a_nested_include_then_retire_it(self):
        self.scan(self.outer, self.inner, "detail.h")
        self.detail.write_bytes(b"/* new */")
        self.assertEqual(set(self.watch.files.changed()), {str(self.detail)})
        self.scan(self.outer, self.inner, self.detail)
        self.assertNotIn(str(self.outer.with_name("detail.h")), self.watch.files.held)
        self.detail.unlink()
        self.assertEqual(set(self.watch.files.changed()), {str(self.detail)})
        self.scan(self.outer, self.inner, "detail.h")
        self.detail.write_bytes(b"/* restored */")
        self.assertEqual(set(self.watch.files.changed()), {str(self.detail)})
        self.inner.write_bytes(b"")
        self.scan(self.outer, self.inner)
        self.detail.unlink()
        self.assertFalse(self.watch.files.changed(read=True))

    def test_failed_preprocessing_keeps_previous_and_newly_reported_inputs(self):
        self.detail.write_bytes(b"")
        self.scan(self.outer, self.inner, self.detail)
        broken = self.outer.with_name("broken.h")
        broken.write_bytes(b"#error broken")
        self.outer.write_text('#include "broken.h"\n#include "sub dir/inner.h"\n')
        self.scan(self.outer, broken, status=1)
        broken.write_bytes(b"")
        self.detail.write_bytes(b"/* changed */")
        self.assertEqual(set(self.watch.files.changed()), {str(self.detail), str(broken)})
        self.outer.write_text('#include "sub dir/inner.h"\n')
        self.scan(self.outer, self.inner, self.detail)
        broken.unlink()
        self.assertFalse(self.watch.files.changed(read=True))
