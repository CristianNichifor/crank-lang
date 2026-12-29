"""Freshness checks when an incremental native build falls back to ordinary lowering."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from crank_lang.frontend.target_files import asked
from crank_lang.tooling import build_watch, check_watch


class ManifestWatchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.enterContext(mock.patch.object(build_watch, "_compiler", return_value=None))

    def test_equal_stamp_edit_blocks_publication_even_after_reusing_an_observation(self):
        for name in ("crank.toml", "crank.lock", "c-inputs.toml"):
            with self.subTest(name=name):
                manifest = self.root / name
                manifest.write_bytes(b"version = 1")
                watch = build_watch.Rounds(None, None, incremental=True)
                with watch.files: asked(manifest)
                frozen = check_watch.stamp(manifest)
                with mock.patch.object(check_watch, "stamp", return_value=frozen):
                    with watch.files:
                        asked(manifest)
                        self.assertFalse(watch.changed_during_round())
                        manifest.write_bytes(b"version = 2")
                        with self.assertRaisesRegex(ValueError, "file changed"):
                            watch.install([], self.root)
                    self.assertEqual(set(watch.changed_during_round()), {str(manifest)})
                    watch.files.forget([str(manifest)])
                    with watch.files: asked(manifest)
                    self.assertFalse(watch.changed_during_round())

    def test_fallback_only_rereads_reached_metadata_during_validation(self):
        source, manifest = self.root / "app.crk", self.root / "crank.lock"
        source.write_bytes(b"source")
        manifest.write_bytes(b"lock")
        watch = build_watch.Rounds(None, None, incremental=True)
        with watch.files:
            asked(source)
            asked(manifest)
        with mock.patch.object(check_watch, "content", wraps=check_watch.content) as read:
            self.assertFalse(watch.files.changed())
            read.assert_not_called()
            self.assertFalse(watch.changed_during_round())
            self.assertEqual([call.args[0] for call in read.call_args_list], [str(manifest)])
        with watch.files: asked(source)
        manifest.unlink()
        self.assertFalse(watch.changed_during_round())
