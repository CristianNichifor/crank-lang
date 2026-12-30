"""#488: a manifest hashes a plain UTF-8 source once, with unchanged identities."""
import os
import tempfile
import unittest
from io import BytesIO, TextIOWrapper
from pathlib import Path
from unittest.mock import patch

from crank_lang.incremental import semantic_dependencies as sd


def _reference(path, raw, source):
    """The identity as computed before #488, or None for changed text."""
    with TextIOWrapper(BytesIO(raw)) as stream:
        if stream.read() != source:
            return None
    return sd.SourceIdentity(path, sd._digest(raw), sd._digest(source.encode("utf-8")))


def _read(raw):
    with TextIOWrapper(BytesIO(raw)) as stream:
        return stream.read()


@unittest.skipUnless(sd._plain_utf8_reader(), "default text reading is not strict UTF-8")
class SourceIdentityShortcut(unittest.TestCase):
    RAWS = (b"", b"fn main() {}\n", "s := \"h\u00e9 \u2603\"\n".encode("utf-8"),
            b"\xef\xbb\xbfa\n", b"a\r\nb\n", b"a\rb", b"a\n\r")

    def test_identity_equals_the_decoding_path(self):
        for raw in self.RAWS:
            source = _read(raw)
            for plain in (True, False):
                with self.subTest(raw=raw, plain=plain):
                    self.assertEqual(sd._source_identity("p", raw, source, plain),
                                     _reference("p", raw, source))

    def test_changed_text_is_rejected_on_both_paths(self):
        for raw in self.RAWS:
            for source in (_read(raw) + " ", "other", "a\r\nb\n", "\ud800"):
                if source == _read(raw):
                    continue
                for plain in (True, False):
                    with self.subTest(raw=raw, source=source, plain=plain):
                        self.assertIsNone(sd._source_identity("p", raw, source, plain))
                        self.assertIsNone(_reference("p", raw, source))

    def test_invalid_utf8_still_raises(self):
        for plain in (True, False):
            with self.assertRaises(UnicodeDecodeError):
                sd._source_identity("p", b"\xff\n", "x\n", plain)

    def test_plain_source_is_hashed_once_and_carriage_returns_twice(self):
        for raw, hashes in ((b"fn main() {}\n", 1), (b"a\r\nb\n", 2)):
            with patch.object(sd, "_digest", wraps=sd._digest) as digest:
                sd._source_identity("p", raw, _read(raw), True)
            self.assertEqual(digest.call_count, hashes, raw)
        with patch.object(sd, "_digest", wraps=sd._digest) as digest:
            sd._source_identity("p", b"fn main() {}\n", "fn main() {}\n", False)
        self.assertEqual(digest.call_count, 2)


@unittest.skipUnless(sd._plain_utf8_reader(), "default text reading is not strict UTF-8")
class ManifestStillHolds(unittest.TestCase):
    def _manifest(self, path, raw, text_sha256=None):
        source = sd.SourceIdentity(str(path), sd._digest(raw),
                                   text_sha256 or sd._digest(_read(raw).encode("utf-8")))
        return sd.DependencyManifest(str(path), str(path.resolve()), (source,), (), (), None,
                                     collections=(), permissions="")

    def _holds(self, manifest):
        with patch.object(sd, "_permissions_identity", return_value=""):
            return sd.manifest_still_holds(manifest, manifest.resolved_entry)

    def test_sources_are_still_compared_by_content(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(os.path.realpath(folder)) / "main.crk"
            for raw in (b"fn main() {}\n", b"a\r\nb\n"):
                with self.subTest(raw=raw):
                    path.write_bytes(raw)
                    manifest = self._manifest(path, raw)
                    self.assertTrue(self._holds(manifest))
                    # A text digest that this file cannot have is a miss.
                    self.assertFalse(self._holds(self._manifest(path, raw, "0" * 64)))
                    path.write_bytes(raw + b" ")
                    self.assertFalse(self._holds(manifest))


if __name__ == "__main__":
    unittest.main()
