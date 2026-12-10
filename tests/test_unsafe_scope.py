import tempfile
import unittest
from pathlib import Path

import frontend
from frontend import Fault, Ty, in_core_collection, plain_pointee, reject_foreign_features
from modules import ModuleLoader


ROOT = Path(__file__).resolve().parents[1]


class Token:
    def __init__(self, file): self.file = file


def load(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "main.uni"
        path.write_text(source)
        return ModuleLoader().load(path)


class UnsafeScopeTests(unittest.TestCase):
    def test_plain_unsafe_block_is_accepted_by_every_target(self):
        program = load("fn main() -> i32 {\n    unsafe {\n        print(1)\n    }\n    return 0\n}\n")
        for target in ("interpreter", "wasm", "direct-wasm"):
            reject_foreign_features(program.program if hasattr(program, "program") else program, target)

    def test_extern_stays_native_only(self):
        source = 'extern "C" fn c_abs(value: i32) -> i32\nfn main() -> i32 {\n    unsafe {\n        return c_abs(-1)\n    }\n}\n'
        program = load(source)
        with self.assertRaises(Fault) as caught:
            reject_foreign_features(program.program if hasattr(program, "program") else program, "wasm")
        self.assertEqual(caught.exception.diagnostic.code, "E212")

    def test_plain_pointees(self):
        for ty in (Ty("u8"), Ty("f64"), Ty("bool"), Ty("Opaque"), Ty("array", Ty("u32"), 4),
                   Ty("Ptr", args=(Ty("u8"),))):
            self.assertTrue(plain_pointee(ty), ty)
        for ty in (Ty("str"), Ty("slice", Ty("u8")), Ty("buffer", Ty("u8")), Ty("error", Ty("u8")),
                   Ty("Point"), Ty("Ptr", args=(Ty("str"),))):
            self.assertFalse(plain_pointee(ty), ty)

    def test_core_collection_membership(self):
        self.assertTrue(in_core_collection(Token(ROOT / "core" / "bytes.uni")))
        self.assertFalse(in_core_collection(Token(ROOT / "examples" / "bytes.uni")))
        self.assertFalse(in_core_collection(Token(None)))


if __name__ == "__main__":
    unittest.main()
