"""Tiny offline checks for the reference compiler archive cache boundary."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/ci_reference_archives.sh"


class ReferenceArchiveCacheTests(unittest.TestCase):
    def run_fetch(self, root, checksum):
        # Select Git Bash explicitly. Windows' system bash invokes WSL,
        # which cannot use the runner's Python and temporary paths.
        bash = "bash"
        if os.name == "nt":
            git = shutil.which("git")
            if git is None: self.skipTest("Git Bash required")
            bash = Path(git).resolve().parents[1] / "bin/bash.exe"
            if not bash.is_file(): self.skipTest("Git Bash required")
        return subprocess.run(
            [bash, "-c", """
                export PATH="$PWD/bin:$PATH" FIXTURE="$PWD/fixture" CURL_LOG="$PWD/curl.log"
                python3() { "$PYTHON_EXE" "$@"; }
                source "$HELPER" && fetch_reference_archive fixture://archive "$CHECKSUM" "$PWD/cache/archive.tar"
            """],
            cwd=root, env={**os.environ, "HELPER": HELPER.as_posix(), "CHECKSUM": checksum,
                           "PYTHON_EXE": Path(sys.executable).as_posix()},
            capture_output=True, text=True, timeout=30)

    def test_workflow_uses_runner_temp_only_in_step_cache_path(self):
        workflow = (ROOT / ".github/workflows/correctness-phase.yml").read_text()
        self.assertNotIn("REFERENCE_ARCHIVE_CACHE: ${{ runner.temp }}", workflow)
        self.assertIn("path: ${{ runner.temp }}/unified-reference-archives", workflow)
        self.assertIn("compiler-archives-v1-${{ runner.os }}-${{ inputs.arch }}-", workflow)

    def test_valid_cached_archive_is_rehashed_without_download(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = b"tiny verified archive fixture\n"
            (root / "fixture").write_bytes(fixture)
            archive = root / "cache/archive.tar"
            archive.parent.mkdir()
            archive.write_bytes(fixture)
            result = self.run_fetch(root, hashlib.sha256(fixture).hexdigest())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("SHA-256 verified reference archive cache", result.stderr)
            self.assertFalse((root / "curl.log").exists())

    def test_invalid_cached_archive_is_redownloaded_and_reverified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = b"replacement verified archive fixture\n"
            (root / "fixture").write_bytes(fixture)
            archive = root / "cache/archive.tar"
            archive.parent.mkdir()
            archive.write_bytes(b"corrupt cache entry")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            curl = bin_dir / "curl"
            curl.write_text("#!/bin/sh\nprintf called >> \"$CURL_LOG\"\n"
                            "while [ $# -gt 0 ]; do if [ \"$1\" = --output ]; then "
                            "shift; cp \"$FIXTURE\" \"$1\"; exit; fi; shift; done\n", newline="\n")
            curl.chmod(0o755)
            result = self.run_fetch(root, hashlib.sha256(fixture).hexdigest())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(archive.read_bytes(), fixture)
            self.assertEqual((root / "curl.log").read_text(), "called")

    def test_cache_verification_without_gnu_sha256sum(self):
        with tempfile.TemporaryDirectory() as temporary:
            # A backslash is a literal POSIX filename byte, not checksum-line escaping.
            root = Path(temporary) / ("cache path name" if os.name == "nt" else "cache path\\name")
            root.mkdir()
            fixture = b"binary archive\x00\xff\r\n"
            archive = root / "cache/archive.tar"
            archive.parent.mkdir()
            archive.write_bytes(fixture)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            missing = bin_dir / "sha256sum"
            missing.write_text("#!/bin/sh\nexit 127\n", newline="\n")
            missing.chmod(0o755)
            curl = bin_dir / "curl"
            curl.write_text("#!/bin/sh\nexit 99\n", newline="\n")
            curl.chmod(0o755)
            result = self.run_fetch(root, hashlib.sha256(fixture).hexdigest())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("SHA-256 verified reference archive cache", result.stderr)
            self.assertEqual(archive.read_bytes(), fixture)

    def test_bad_download_fails_closed_and_is_not_cached(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "fixture").write_bytes(b"bad download")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            curl = bin_dir / "curl"
            curl.write_text("#!/bin/sh\nwhile [ $# -gt 0 ]; do if [ \"$1\" = --output ]; then "
                            "shift; cp \"$FIXTURE\" \"$1\"; exit; fi; shift; done\n", newline="\n")
            curl.chmod(0o755)
            result = self.run_fetch(root, hashlib.sha256(b"expected bytes").hexdigest())
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((root / "cache/archive.tar").exists())
            self.assertIn("failed SHA-256 verification", result.stderr)


if __name__ == "__main__":
    unittest.main()
