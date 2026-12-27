"""Manifest selection for build and read-only inspection must agree."""
from contextlib import chdir
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.project_entry import build_defaults, describe_build, project_entry


class DescribeBuildTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name).resolve()
        self.config = self.root / "crank.toml"
        self.src = self.root / "src"
        self.src.mkdir()
        self.entry = self.src / "app.crk"

    def test_inspect_before_creating_a_project_does_not_change_build(self):
        with chdir(self.src):
            report = describe_build()
            self.assertEqual(report, {
                "manifest": None, "entry": str(self.src / "main.crk"), "target": "both",
                "profile": "hosted", "memory_limit": None, "wasm_memory_pages": None,
                "sources": dict.fromkeys(("entry", "target", "profile", "memory_limit", "wasm_memory_pages"), "default"),
            })
            with self.assertRaisesRegex(ValueError, "Pass a source file"): project_entry(self.src)
            self.assertEqual(list(self.src.iterdir()), [])

    def test_nearest_project_and_explicit_entry(self):
        self.config.write_text('[build]\nentry="src/app.crk"\nprofile="bounded"\nmemory-limit="2MiB"\n')
        self.entry.touch()
        with chdir(self.root):
            self.assertEqual(describe_build()["entry"], str(project_entry(self.root)))
            self.assertEqual(describe_build()["sources"]["entry"], "build")
            inner = self.src / "crank.toml"
            inner.write_text('[target.wasm]\nprofile="freestanding"\n')
            with self.assertRaisesRegex(ValueError, "regular file"): describe_build()
            report = describe_build("src/app.crk", "wasm")
            self.assertEqual(report["manifest"], str(inner))
            self.assertEqual(report["entry"], str(self.entry))
            self.assertEqual(report["sources"]["entry"], "flag")
            self.assertEqual(report["profile"], "freestanding")
            self.assertIsNone(report["memory_limit"])

    def test_equal_combined_defaults_keep_the_origin_of_each_field(self):
        self.config.write_text('[build]\nprofile="hosted"\n[target.native]\nmemory-limit="1KB"\n'
                               '[target.wasm]\nprofile="hosted"\nmemory-limit="1000B"\n')
        report = describe_build(self.entry)
        self.assertEqual(report["sources"]["profile"], "build+target.wasm")
        self.assertEqual(report["sources"]["memory_limit"], "target.native+target.wasm")
        self.assertEqual(report["memory_limit"], 1000)
        with self.config.open("a") as out: out.write('[target.both]\nprofile="bounded"\n')
        for target in ("native", "wasm", "both"):
            with self.subTest(target=target):
                report = describe_build(self.entry, target)
                self.assertEqual(report["sources"]["target"], "flag")
                self.assertEqual((report["profile"], report["memory_limit"]), build_defaults(self.entry, target))
        self.assertEqual(report["sources"]["profile"], "target.both")
        self.assertEqual(report["sources"]["memory_limit"], "target.native+target.wasm")

    def test_flags_independently_override_conflicts(self):
        self.config.write_text('[target.wasm]\nprofile="bounded"\nmemory-limit="2MiB"\n')
        for options in ({}, {"profile": "hosted"}, {"memory_limit": 1024}):
            with self.subTest(options=options):
                with self.assertRaises(ValueError) as build: build_defaults(self.entry, "both", **options)
                with self.assertRaises(ValueError) as env: describe_build(self.entry, **options)
                self.assertEqual(str(env.exception), str(build.exception))
        report = describe_build(self.entry, profile="bounded", memory_limit=1024)
        self.assertEqual((report["profile"], report["memory_limit"]), ("bounded", 1024))
        for field in ("profile", "memory_limit"): self.assertEqual(report["sources"][field], "flag")

    def test_pages_suppress_manifest_limit_and_preserve_build_diagnostics(self):
        self.config.write_text('[build]\nmemory-limit="1MiB"\n')
        report = describe_build(self.entry, "wasm", wasm_memory_pages=4)
        self.assertIsNone(report["memory_limit"])
        self.assertEqual(report["wasm_memory_pages"], 4)
        self.assertEqual(report["sources"]["memory_limit"], "default")
        self.assertEqual(report["sources"]["wasm_memory_pages"], "flag")
        for options, message in (({"target": "native"}, "requires --target wasm"),
                                 ({"profile": "bounded"}, "E810"),
                                 ({"memory_limit": 1024}, "cannot be combined"),
                                 ({"wasm_memory_pages": 1}, "2 to 65536")):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                describe_build(self.entry, **({"target": "wasm", "wasm_memory_pages": 4} | options))

    def test_bad_unused_target_table_is_still_checked(self):
        self.config.write_text('[target.native]\nmemory-limit="1"\n')
        with self.assertRaisesRegex(ValueError, "E414.*requires units"):
            describe_build(self.entry, "wasm", memory_limit=1024)
