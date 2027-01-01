"""Native linkage and prologue order on synthetic edited graphs, without a build."""
from random import Random
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend


def reference(names, given, needs, inline, definitions, signatures, symbols, sort=sorted):
    """The original depth-first expansion, including its declaration and body split."""
    seen, declared, bodies = set(given), [], []

    def visit(names):
        for name in sort(names - seen, key=lambda n: symbols.get(n, n)):
            if name in seen: continue
            seen.add(name)
            visit(needs.get(name, frozenset()))
            if name in inline:
                declaration, body = inline[name]
                if declaration: declared.append(declaration)
                bodies.append(body)
            elif name in definitions or name in signatures:
                declared.append(definitions.get(name) or signatures[name])

    visit(names)
    return "".join(text + "\n" for text in declared + bodies), seen


class NativeUnitDependencies(unittest.TestCase):
    def test_unit_assembly_preserves_blank_units_newlines_and_nonascii(self):
        for prefix in ("", "header", "header\n"):
            for lines in ([], [""], ["a", "b"], ["é\n", "", "last\n"]):
                with self.subTest(prefix=prefix, lines=lines):
                    self.assertEqual(backend._c_lines(prefix, lines), prefix + "\n".join(lines) + "\n")

    def test_self_references_and_common_header_do_not_trigger_more_sorts(self):
        names = {f"reader_{i}" for i in range(128)}
        needs = {name: frozenset((name, "common")) for name in names}
        signatures = {name: name + ";" for name in names}
        args = (names, {"common"}, needs, {}, {}, signatures, {})
        with patch.object(backend, "sorted", wraps=sorted, create=True) as calls:
            expected = reference(*args, sort=calls)
            self.assertEqual(calls.call_count, 129)
            calls.reset_mock()
            self.assertEqual(backend._native_prologue(*args), expected)
            self.assertEqual(calls.call_count, 1)

    def test_edits_preserve_exact_order_across_diamonds_cycles_and_inline_bodies(self):
        rng = Random(314)
        names = [f"name{i}" for i in range(24)]
        definitions = {n: "type " + n for n in names[:8]}
        signatures = {n: n + ";" for n in names[8:16]}
        inline = {n: (n + ";" if i % 2 else "", "body " + n)
                  for i, n in enumerate(names[16:20])}
        symbols = {n: f"u_function_{24 - i}" for i, n in enumerate(names[8:])}
        needs = {name: {name} for name in names[:20]}
        for _ in range(100):
            owner = rng.choice(names[:20])
            needs[owner] = frozenset(rng.sample(names, rng.randrange(6)))
            args = (set(rng.sample(names, 8)), set(rng.sample(names, 4)),
                    needs, inline, definitions, signatures, symbols)
            self.assertEqual(backend._native_prologue(*args), reference(*args))

    def test_long_chain_uses_no_python_recursion(self):
        names = [str(i) for i in range(3000)]
        needs = {n: {n, child} for n, child in zip(names, names[1:])}
        text, seen = backend._native_prologue({"0"}, set(), needs, {}, {n: n for n in names}, {}, {})
        self.assertEqual(text.splitlines(), names[::-1])
        self.assertEqual(seen, set(names))

    def test_linkage_looks_up_the_caller_unit_once_even_when_calls_move(self):
        class Units(dict):
            probes = 0

            def __getitem__(self, key):
                self.probes += 1
                return super().__getitem__(key)

        units = Units(left="a", right="b", helper="a")
        for caller in ("left", "right", "left"):
            references = {caller: {"helper", caller, "header", "inline"}}
            shared = {"external"}
            expected = shared.copy()
            units.probes = 0
            for fn, names in references.items():
                expected |= {n for n in names if units.get(n, units[fn]) != units[fn]}
            self.assertEqual(units.probes, 8)
            units.probes = 0
            backend._share_cross_unit_calls(shared, references, units)
            self.assertEqual(units.probes, 1)
            self.assertEqual(shared, expected)
