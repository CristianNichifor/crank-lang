"""One error enum can include any two public error enums of core:, because no two of them declare one name."""
from itertools import combinations
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.frontend.modules import compile_path

ENUMS = [(path.stem, name) for path in sorted((ROOT / 'core').glob('*.crk'))
         for name in re.findall(r'^pub error (\w+)', path.read_text(encoding='utf-8'), re.M)]
# These clash until the names of core:http and core:listener change as well.
KNOWN = {('fs', 'listener'), ('io', 'listener'), ('listener', 'watch'), ('http', 'http_chunked'), ('http', 'http_stream'),
         ('http', 'http_write'), ('http_chunked', 'http_exchange'), ('http_chunked', 'http_stream'), ('http_chunked', 'http_write'),
         ('http_exchange', 'http_stream'), ('http_exchange', 'http_write')}


class CoreErrorNames(unittest.TestCase):
    def variants(self, *enums):
        """For each enum, its variants with the enum that declares each, from one program that includes every one."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(''.join(f'import "core:{module}"\n' for module in dict.fromkeys(m for m, _ in enums))
                            + ''.join(f'error Holds{i} {{ include {m}.{name} }}\n' for i, (m, name) in enumerate(enums))
                            + 'fn main() { }\n', encoding='utf-8')
            program, *_ = compile_path(path)
        found = {node.value.rpartition('__')[2]: {v.value: v.attrs['origin'] for v in node.children}
                 for node in program.children if node.attrs.get('error_enum') and 'Holds' in str(node.value)}
        return [found[f'Holds{i}'] for i in range(len(enums))]

    def test_every_pair_can_be_included_together(self):
        self.assertGreater(len(ENUMS), 60)
        clashes = {}
        for (first, held), (second, other) in combinations(zip(ENUMS, self.variants(*ENUMS)), 2):
            names = [name for name in held if name in other and held[name] != other[name]]
            if names: clashes[f'{".".join(first)} and {".".join(second)}'] = (first[0], second[0]), names
        new = {pair: names for pair, (modules, names) in clashes.items() if modules not in KNOWN}
        self.assertEqual(new, {}, 'Give the variant a name of its own, or declare it once in a module that both include, as core:room_error is.')
        self.assertEqual({modules for modules, _ in clashes.values()}, KNOWN)


if __name__ == '__main__':
    unittest.main()
