"""applications/table_store on the interpreter, which is the slowest way to run it."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from table_store_cases import Store  # noqa: E402


class TableStoreInterpreterTests(Store, unittest.TestCase):
    def test_every_command_and_the_same_bytes(self): self.every_command("interpreter")


if __name__ == "__main__":
    unittest.main()
