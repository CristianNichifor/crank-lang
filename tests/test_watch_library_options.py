"""Validate shared watch options before entering a persistent build loop."""
from contextlib import redirect_stderr
import io
import unittest
from unittest import mock

import crank
from crank_lang.tooling import build_watch


class WatchLibraryOptions(unittest.TestCase):
    def invoke(self, platform, *options, accepted=False):
        words = ["build", "--watch", "--native-artifact", "shared", *options, "main.crk"]
        errors = io.StringIO()
        with mock.patch.object(build_watch, "sys", platform=platform), redirect_stderr(errors), \
                mock.patch.object(build_watch, "watch", return_value=0) as watch:
            if accepted:
                self.assertEqual(crank.main(words), 0)
                watch.assert_called_once()
                self.assertTrue(watch.call_args.kwargs["incremental"])
                self.assertEqual(watch.call_args.args[1], words)
            else:
                with self.assertRaises(SystemExit) as ended:
                    crank.main(words)
                self.assertEqual(ended.exception.code, 2)
                self.assertIn("error: --watch", errors.getvalue())
                watch.assert_not_called()

    def test_only_hosted_incremental_linux_enters_watch(self):
        incremental = ("--watch-compiler", "incremental")
        self.invoke("linux", *incremental, accepted=True)
        self.invoke("linux", *incremental, "--profile", "hosted", "--target", "native", accepted=True)
        self.invoke("linux")
        self.invoke("linux", "--watch-compiler", "fresh")
        for platform in ("darwin", "win32"):
            with self.subTest(platform=platform):
                self.invoke(platform, *incremental)
        for options in (("--profile", "bounded"), ("--profile", "freestanding"),
                        ("--memory-limit", "1048576"), ("--target", "both"), ("--emit", "c")):
            with self.subTest(options=options):
                self.invoke("linux", *incremental, *options)
