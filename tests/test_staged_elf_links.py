"""Model successive watch saves without starting Clang or a linker."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend, native_build


@unittest.skipUnless(sys.platform == "linux", "the native driver trace is Linux-only")
class StagedElfLinks(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.out = self.root / "published"
        self.out.mkdir()
        self.clang = self.root / "clang"
        compiler = self.root / "clang-22"
        compiler.write_bytes(b"\x7fELFdriver")
        self.clang.symlink_to(compiler)
        self.ld = self.root / "bin" / "ld"
        self.ld.parent.mkdir()
        self.ld.write_bytes(b"\x7fELFlinker")
        self.driver = f'clang version 22\n "{compiler}" "-cc1" "-emit-obj" "-o" "unit.o" "-x" "c" "-"'
        self.linking = f' "{self.ld}" "-o" "a.out" "unit.o" "-lm" "-lc"'

        self.lib = self.root / "libs" / "number.a"
        self.lib.parent.mkdir()
        self.lib.write_bytes(b"first")
        self.links = []
        self.enterContext(patch.dict(os.environ, PATH=str(self.root), clear=True))
        self.enterContext(patch.object(native_build, "LINK_FOLDERS", ()))
        self.enterContext(patch.object(native_build, "LINK_MARGIN", 0))
        self.enterContext(patch.object(backend.compiler_process, "run", self.run_link))

    def run_link(self, command, **options):
        dest = Path(command[command.index("-o") + 1])
        self.assertNotEqual(dest.parent, self.out)
        self.links.append(command)
        dest.write_bytes(f"image {len(self.links)}".encode())
        dest.chmod(0o751)
        if "fail" in command:
            raise subprocess.CalledProcessError(1, command)
        for word in command:
            if word.startswith("--dependency-file="):
                rule = Path(word.split("=", 1)[1])
                rule.write_text(f"{dest}:\n{command[1]}\n{self.lib}\n")

    def save(self, *flags, name="program", digest="object", cached=True, publish=True,
             reusable=True, linking=None, driver=None):
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            stage = Path(temporary)
            (stage / ".native-cache").mkdir()
            obj = (self.out if cached else stage) / ".native-cache" / "unit.o"
            image = stage / name
            command = [str(self.clang), str(obj), *flags, "-o", str(image)]
            backend._link_reusing(command, stage, reusable=reusable,
                                  linking=self.linking if linking is None else linking,
                                  driver=self.driver if driver is None else driver,
                                  published=self.out, generated={str(obj): digest})
            self.assertEqual(image.stat().st_mode & 0o777, 0o751)
            answer = image.read_bytes()
            if publish:
                native_build.publish_cache(stage, self.out)
                image.replace(self.out / name)
            return answer

    def test_new_and_reused_units_have_the_same_key_for_both_images(self):
        for name in ("program", "module.so"):
            with self.subTest(name=name):
                first = self.save(name=name, cached=False)
                count = len(self.links)
                self.assertEqual(self.save(name=name), first)
                self.assertEqual(self.save(name=name, cached=False), first)
                self.assertEqual(len(self.links), count)
        self.assertEqual(len(self.links), 2)

    def test_rebuilt_unit_bytes_and_flags_are_link_inputs(self):
        self.save(cached=False)
        self.save(cached=False, digest="changed")
        self.save("-Wl,-z,now", digest="changed")
        self.save("-Wl,-z,now", digest="changed")
        self.assertEqual(len(self.links), 3)

    def test_reject_changed_tool_library_environment_and_unknown_inputs(self):
        self.save()
        self.lib.write_bytes(b"replacement")
        self.save()
        self.clang.write_bytes(b"\x7fELFnew driver")
        self.save()
        with patch.dict(os.environ, LD_RUN_PATH="/different"):
            self.save()
        self.save(linking=self.linking + ' "@options"')
        self.save(linking=self.linking + ' "@options"')
        self.save(reusable=False)
        self.assertEqual(len(self.links), 7)

    def assert_uncached(self, *args, **kwargs):
        count = len(self.links)
        self.save(*args, **kwargs)
        self.save(*args, **kwargs)
        self.assertEqual(len(self.links), count + 2)

    def test_skip_wrapper_scripts_even_if_the_driver_reports_normal_jobs(self):
        for tool in (self.clang, self.ld):
            with self.subTest(tool=tool):
                before = tool.read_bytes()
                tool.write_bytes(b"#!/bin/sh")
                self.assert_uncached("-shared", name="module.so")
                tool.write_bytes(before)

    def test_skip_linker_scripts_in_probe_and_actual_commands(self):
        for flags in ("-Tscript", "-T script", "--script=script", "--script script", "-dTscript"):
            with self.subTest(flags=flags):
                self.assert_uncached(linking=self.linking + " " + flags)
                self.assert_uncached("-Wl," + flags.replace(" ", ","))
                self.assert_uncached("-Xlinker", *flags.split())
        self.assert_uncached("-B/custom/tools")
        self.assert_uncached("-fuse-ld=custom")
        self.assert_uncached("--ld-path=/usr/local/bin/ld")
        self.assert_uncached("-Wl,@options")

    def test_skip_unknown_or_configured_drivers_and_incomplete_traces(self):
        for trace in ("", "unexpected", self.driver + "\n" + self.driver,
                      self.driver.replace("clang-22", "another"),
                      'Configuration file: test.cfg\n' + self.driver):
            with self.subTest(driver=trace): self.assert_uncached(driver=trace)
        for trace in ("", '"/usr/bin/ld"', '"ld" "-o" "a.out" "unit.o"',
                      self.linking + ' "', self.linking + '\nextra'):
            with self.subTest(linking=trace): self.assert_uncached(linking=trace)
        with patch.dict(os.environ, CCC_OVERRIDE_OPTIONS="+-Wl,-Tscript"):
            self.assert_uncached()

    def test_use_the_traced_linker_and_report_unknown_dependencies(self):
        self.save()
        self.ld.write_bytes(b"\x7fELFnew linker")
        self.save()
        self.save()
        self.assertEqual(len(self.links), 2)
        from unittest.mock import Mock
        tools = Mock()
        with patch.object(backend, "TOOLS", [tools]):
            self.save("-Tscript")
        tools.link.assert_called_once_with(None)

    def test_damaged_image_mode_and_receipt_trigger_relink(self):
        self.save()
        image = self.out / "program"
        image.chmod(0o640)
        self.save()
        image.write_bytes(b"damaged")
        self.save()
        receipt = self.out / ".native-cache" / "link-program.json"
        receipt.write_text("{")
        self.save()
        for missing in ("inputs", "mode"):
            saved = json.loads(receipt.read_text())
            del saved[missing]
            receipt.write_text(json.dumps(saved))
            self.save()
        for broken in ([], {}):
            saved = json.loads(receipt.read_text())
            saved["inputs"]["files"] = broken
            receipt.write_text(json.dumps(saved))
            self.save()
        self.assertEqual(len(self.links), 8)

    def test_failed_or_rejected_build_does_not_replace_a_good_image_or_receipt(self):
        first = self.save()
        receipt = self.out / ".native-cache" / "link-program.json"
        saved = receipt.read_bytes()
        with self.assertRaises(subprocess.CalledProcessError):
            self.save("fail")
        self.assertNotEqual(self.save(digest="edited", publish=False), first)
        self.assertEqual((self.out / "program").read_bytes(), first)
        self.assertEqual(receipt.read_bytes(), saved)
        count = len(self.links)
        self.assertEqual(self.save(), first)
        self.assertEqual(len(self.links), count)
