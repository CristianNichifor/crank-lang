"""core:option with a payload type that has a Cleanup impl."""
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.interpreter.runtime import Interpreter


class OptionDropTests(unittest.TestCase):
    def test_option_of_drop_type_unwraps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'main.crk')
            path.write_text('import "base:cleanup"\nimport "core:option"\ntype T { id: i32 }\n'
                            'impl cleanup.Cleanup for T { fn cleanup(self: mut Self) { print("drop", self.id) } }\n'
                            'fn probe() -> i32 {\n    let a = option.Option(T).Some(T { id: 1 })\n'
                            '    let x = option.unwrap_or(move a, T { id: 2 })\n'
                            '    let y = option.unwrap_or(option.Option(T).None, T { id: 3 })\n'
                            '    return x.id * 10 + y.id\n}\nfn main() {}\n')
            vm = Interpreter(checked(path))
            self.assertEqual(vm.run('probe'), 13)
            self.assertEqual(vm.live, 0)


if __name__ == '__main__':
    unittest.main()
