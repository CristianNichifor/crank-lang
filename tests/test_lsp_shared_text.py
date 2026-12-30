"""A store that shares what was read of a file says what a store that reads it anew says."""
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.tooling import lsp_store  # noqa: E402
from crank_lang.tooling.lsp_store import BufferStore, Stores  # noqa: E402


class Hashes:
    """Counts the digests that lsp_store makes of buffer text."""

    def __init__(self): self.made = 0

    def __call__(self, data):
        self.made += 1
        return sha256(data)


class SharedFactsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.entry = self.folder / "main.crk"
        self.other = self.folder / "other.crk"
        self.entry.write_bytes(b"one\n")
        self.other.write_bytes(b"two\r\n")
        self.buffers = {}

    def store(self, facts=None, entry=None):
        store = BufferStore(entry or self.entry, self.buffers)
        store.facts = facts
        return store

    def read(self, store, path):
        """As ModuleStore._text keeps what it read."""
        held = store.held[path] = store.read_file(path)
        return held

    def fresh(self, path):
        """What a store that knows nothing makes of the file as it is now."""
        return self.read(self.store(), path)

    def test_an_unchanged_buffer_is_not_hashed_again(self):
        self.buffers[str(self.entry)] = "text\r\n"
        store, hashes = self.store(), Hashes()
        with patch.object(lsp_store, "sha256", hashes):
            first = self.read(store, self.entry)
            self.assertEqual(hashes.made, 1)
            # An equal text that is another object, as a client may send it.
            self.buffers[str(self.entry)] = "".join(["text", "\r\n"])
            self.assertIs(self.read(store, self.entry), first)
            self.assertEqual(hashes.made, 1)
        self.assertEqual(first, self.fresh(self.entry))
        self.assertEqual(first[0], sha256(b"text\r\n").hexdigest())
        self.assertEqual(first[1], "text\r\n")

    def test_an_edited_buffer_is_hashed(self):
        self.buffers[str(self.entry)] = "before"
        facts = {}
        store = self.store(facts)
        before = self.read(store, self.entry)
        for text in ("after!", "after", "before"):  # one of the same length, and the first text again
            self.buffers[str(self.entry)] = text
            held = self.read(store, self.entry)
            self.assertEqual(held, self.fresh(self.entry))
            self.assertEqual(held[:3], (sha256(text.encode()).hexdigest(), text, sha256(text.encode()).hexdigest()))
            self.assertEqual(facts[self.entry, True], held)
        self.assertEqual(held, before)

    def test_another_store_takes_the_buffer_without_a_digest(self):
        self.buffers[str(self.entry)] = "shared text"
        facts = {}
        first = self.read(self.store(facts), self.entry)
        hashes = Hashes()
        with patch.object(lsp_store, "sha256", hashes):
            second = self.read(self.store(facts, self.other), self.entry)
            self.assertEqual(hashes.made, 0)
            self.assertIs(second, first)
            self.buffers[str(self.entry)] = "shared text, edited"
            third = self.read(self.store(facts, self.other), self.entry)
            self.assertEqual(hashes.made, 1)
        self.assertEqual(third, self.fresh(self.entry))
        self.assertNotEqual(third, first)

    def test_another_store_takes_the_file_while_its_bytes_stay(self):
        facts = {}
        first = self.read(self.store(facts), self.other)
        self.assertEqual(first, self.fresh(self.other))
        self.assertEqual(first[1], "two\n")
        second_store = self.store(facts, self.other)
        self.assertIs(second_store.read_file(self.other), first)
        self.assertEqual(second_store.held, {})  # only _text keeps what was read
        self.other.write_bytes(b"three\n")
        changed = self.read(self.store(facts), self.other)
        self.assertEqual(changed, self.fresh(self.other))
        self.assertEqual(changed[1], "three\n")
        self.assertEqual(facts[self.other, False], changed)
        # Other line endings are other bytes of the same text.
        self.other.write_bytes(b"three\r\n")
        endings = self.read(self.store(facts), self.other)
        self.assertEqual(endings, self.fresh(self.other))
        self.assertEqual(endings[0], sha256(b"three\r\n").hexdigest())
        self.assertEqual(endings[1:], changed[1:])

    def test_a_buffer_and_a_file_of_the_same_bytes_stay_apart(self):
        facts = {}
        file = self.read(self.store(facts), self.other)
        self.buffers[str(self.other)] = "two\r\n"
        store = self.store(facts)
        buffer = self.read(store, self.other)
        self.assertEqual(buffer[1], "two\r\n")
        self.assertEqual(file[1], "two\n")
        self.assertEqual(buffer[0], file[0])  # the same bytes
        self.assertEqual(buffer, self.fresh(self.other))
        # The buffer closes: the same store reads the file, as one without facts does.
        del self.buffers[str(self.other)]
        self.assertEqual(self.read(store, self.other), file)
        self.assertEqual(self.read(store, self.other), self.fresh(self.other))
        self.assertNotIn(self.other, store.from_buffers)
        self.buffers[str(self.other)] = "two\r\n"
        self.assertEqual(self.read(self.store(facts), self.other), buffer)

    def test_a_missing_file_leaves_nothing_behind(self):
        facts = {}
        self.read(self.store(facts), self.other)
        self.other.unlink()
        store = self.store(facts)
        with self.assertRaises(OSError): store.read_file(self.other)
        self.assertEqual(store.held, {})

    def test_the_facts_are_bounded(self):
        facts = {}
        store = self.store(facts)
        with patch.object(lsp_store, "MAX_FACTS", 2):
            for name in ("a", "b", "c"):
                path = self.folder / f"{name}.crk"
                self.buffers[str(path)] = name
                held = self.read(store, path)
                self.assertEqual(held[1], name)
                self.assertLessEqual(len(facts), 2)
        self.assertEqual(facts, {(path, True): held})

    def test_closing_the_last_document_releases_shared_text(self):
        from crank_lang.tooling.lsp_server import Server
        server = Server(lambda *args: None)
        path = self.folder / "closed.crk"
        server.documents[str(path)] = ""
        for stores in (server.stores, server.reference_stores):
            stores.facts[path, True] = ("digest", "", "digest", frozenset())
        server.handle({"method": "textDocument/didClose", "params": {"textDocument": {"uri": path.as_uri()}}})
        self.assertFalse(server.stores.facts)
        self.assertFalse(server.reference_stores.facts)

    def test_every_store_of_a_session_has_the_same_facts(self):
        made = []

        class Fake:
            def __init__(self, entry, buffers): made.append(self)
            def crowded(self): return False
            def check_resident(self): return "found"

        stores = Stores(2, Fake)
        self.assertEqual(stores.check("a", {}, True), ("found", made[0]))
        self.assertEqual(stores.check("b", {}, True), ("found", made[1]))
        self.assertIs(made[0].facts, stores.facts)
        self.assertIs(made[1].facts, stores.facts)
        self.assertIsNone(BufferStore.facts)


if __name__ == "__main__":
    unittest.main()
