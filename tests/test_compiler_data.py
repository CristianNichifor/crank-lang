"""Dense-index primitives: ids, IndexVec, HashIndex, U32Map, Interner, BitSet."""
import random
import unittest
from array import array

from crank_lang.frontend import compiler_data
from crank_lang.frontend.compiler_data import (BitSet, HashIndex, IndexVec, Interner, NO_ID, NodeId, SymbolId,
                           U32Map, hash_bytes, hash_u32)


class IndexTypeTests(unittest.TestCase):
    def test_ids_are_plain_ints_with_distinct_static_types(self):
        symbol, node = SymbolId(3), NodeId(3)
        self.assertIs(type(symbol), int)
        self.assertIs(type(node), int)
        self.assertIsNot(SymbolId, NodeId)
        self.assertEqual(NO_ID, 2**32 - 1)

    def test_hashes_stay_within_u32_and_match_the_core_fold(self):
        self.assertEqual(hash_bytes(b""), 7)
        self.assertEqual(hash_bytes(b"a"), 7 * 31 + 97)
        self.assertEqual(hash_bytes(b"ab"), ((7 * 31 + 97) * 31 + 98) % 1000000007)
        self.assertLess(max(hash_bytes(bytes([b]) * n) for b in (0, 255) for n in range(64)), 2**30)
        for key in (0, 1, 2**31, 2**32 - 1):
            self.assertTrue(0 <= hash_u32(key) < 2**32)
            self.assertLess(key * 2654435761, 2**64)


class IndexVecTests(unittest.TestCase):
    def test_push_returns_dense_ids_in_insertion_order(self):
        names = IndexVec(SymbolId)
        self.assertEqual([names.push(text) for text in "abc"], [0, 1, 2])
        self.assertEqual((len(names), names.next_id(), list(names.ids())), (3, 3, [0, 1, 2]))
        names[1] = "B"
        self.assertEqual(list(names), ["a", "B", "c"])
        self.assertEqual(names[2], "c")

    def test_flat_storage_holds_only_scalars_of_its_width(self):
        ends = IndexVec(SymbolId, "I", [4, 9])
        self.assertIsInstance(ends.items, array)
        self.assertEqual(ends.push(2**32 - 1), 2)
        with self.assertRaises(OverflowError):
            ends.push(2**32)
        with self.assertRaises(TypeError):
            ends.push("text")
        self.assertEqual(list(ends), [4, 9, 2**32 - 1])

    def test_negative_and_non_integer_indexes_are_rejected(self):
        values = IndexVec(NodeId, None, [10, 20])
        for bad in (-1, 1.0, True, slice(0, 1), NO_ID):
            with self.subTest(bad=bad), self.assertRaises(IndexError):
                values[bad]
        with self.assertRaises(IndexError):
            values[-1] = 5
        self.assertEqual(list(values), [10, 20])


class HashIndexTests(unittest.TestCase):
    def test_capacity_must_be_a_power_of_two(self):
        for bad in (0, 2, 3, 24, 16.0):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                HashIndex(bad)

    def test_colliding_hashes_are_separated_by_the_key_check(self):
        keys = ["k%d" % i for i in range(200)]
        index = HashIndex(4)
        for entry, key in enumerate(keys):
            self.assertEqual(index.find(5, lambda e, key=key: keys[e] == key), NO_ID)
            index.insert(5, entry)                      # every key collides
        self.assertEqual(len(index), 200)
        for entry, key in enumerate(keys):
            self.assertEqual(index.find(5, lambda e, key=key: keys[e] == key), entry)
        self.assertEqual(index.find(6, lambda e: True), NO_ID)

    def test_growth_keeps_a_power_of_two_table_at_most_three_quarters_full(self):
        index = HashIndex(4)
        for entry in range(1000):
            index.insert(hash_u32(entry), entry)
            capacity = len(index.slots)
            self.assertEqual(capacity & (capacity - 1), 0)
            self.assertLessEqual(len(index) * 4, capacity * 3)
            self.assertEqual(len(index.hashes), capacity)
        self.assertEqual(sorted(slot - 1 for slot in index.slots if slot), list(range(1000)))
        for position, slot in enumerate(index.slots):
            if slot:
                self.assertEqual(index.hashes[position], hash_u32(slot - 1))

    def test_clone_is_independent(self):
        index = HashIndex(4)
        index.insert(1, 0)
        other = index.clone()
        other.insert(2, 1)
        self.assertEqual((len(index), len(other)), (1, 2))
        self.assertEqual(index.find(2, lambda e: True), NO_ID)
        with self.assertRaises(OverflowError):
            index.insert(1, NO_ID)


class U32MapTests(unittest.TestCase):
    def test_matches_a_dictionary_and_iterates_in_insertion_order(self):
        rng = random.Random(20261210)
        table, model = U32Map(), {}
        for _ in range(4000):
            key = rng.choice((rng.randrange(64), rng.randrange(2**32), rng.randrange(64) << 20))
            value = rng.randrange(2**32)
            table.set(key, value)
            model[key] = value
        self.assertEqual(len(table), len(model))
        self.assertEqual(list(table.items()), list(model.items()))
        for key, value in model.items():
            self.assertIn(key, table)
            self.assertEqual(table.get(key), value)
        for key in (2**32 - 1, 12345678):
            if key not in model:
                self.assertNotIn(key, table)
                self.assertEqual(table.get(key), NO_ID)
                self.assertIsNone(table.get(key, None))

    def test_out_of_range_entries_leave_the_map_unchanged(self):
        table = U32Map()
        table.set(1, 2)
        for key, value in ((2**32, 0), (-1, 0), (5, 2**32), (5, -1)):
            with self.subTest(key=key, value=value), self.assertRaises(OverflowError):
                table.set(key, value)
        self.assertEqual(list(table.items()), [(1, 2)])
        self.assertEqual((len(table.keys), len(table.values), len(table.index)), (1, 1, 1))
        self.assertNotIn(5, table)


class InternerTests(unittest.TestCase):
    def assert_flat_storage_matches(self, symbols):
        self.assertEqual(len(symbols), len(symbols.texts))
        start = 0
        for symbol, text in enumerate(symbols.texts):
            encoded = text.encode("utf-8")
            end = symbols.ends[symbol]
            self.assertEqual(bytes(symbols.data[start:end]), encoded)
            self.assertEqual(symbols.data_of(symbol), encoded)
            self.assertEqual(symbols.find_bytes(encoded), symbol)
            self.assertEqual(symbols.find(text), symbol)
            start = end
        self.assertEqual(start, len(symbols.data))
        self.assertEqual(len(symbols.index), len(symbols))

    def test_equal_spellings_share_one_dense_id_and_one_string(self):
        symbols = Interner()
        words = ["total", "", "x", "total_2", chr(0xE9), chr(0x540D) + chr(0x524D), "x" * 300]
        ids = [symbols.intern(word) for word in words]
        self.assertEqual(ids, list(range(len(words))))
        for word, symbol in zip(words, ids):
            copy = "".join(list(word))            # equal text, different object
            self.assertEqual(symbols.intern(copy), symbol)
            self.assertIs(symbols.text(symbol), word)
        self.assertEqual(len(symbols), len(words))
        self.assertIsNone(symbols.find("absent"))
        self.assertEqual(symbols.find_bytes(b"absent"), NO_ID)
        self.assert_flat_storage_matches(symbols)

    def test_prefixes_and_adjacent_spellings_do_not_alias(self):
        symbols = Interner()
        words = ["ab", "a", "b", "abc", "bc", "c", "", "abcabc"]
        ids = [symbols.intern(word) for word in words]
        self.assertEqual(len(set(ids)), len(words))
        self.assert_flat_storage_matches(symbols)

    def test_many_symbols_survive_growth(self):
        symbols = Interner()
        words = ["name_%d" % (i * 7919 % 5000) for i in range(5000)]
        ids = [symbols.intern(word) for word in words]
        self.assertEqual(ids, list(range(5000)))
        self.assertEqual([symbols.intern(word) for word in reversed(words)], ids[::-1])
        self.assert_flat_storage_matches(symbols)

    def test_ids_do_not_depend_on_the_hash_function(self):
        words = ["w%d" % i for i in range(300)]
        original = compiler_data.hash_bytes
        try:
            compiler_data.hash_bytes = lambda data: 1    # all collide
            symbols = Interner()
            self.assertEqual([symbols.intern(word) for word in words], list(range(300)))
            self.assert_flat_storage_matches(symbols)
        finally:
            compiler_data.hash_bytes = original

    def test_clone_keeps_ids_and_diverges_afterwards(self):
        base = Interner()
        for word in ("fn", "let", "{"):
            base.intern(word)
        left, right = base.clone(), base.clone()
        self.assertEqual(left.intern("let"), 1)
        self.assertEqual(left.intern("left"), 3)
        self.assertEqual(right.intern("right"), 3)
        self.assertEqual(len(base), 3)
        self.assertIsNone(base.find("left"))
        self.assertTrue(left.extends(base) and right.extends(base) and base.extends(base))
        self.assertFalse(base.extends(left))
        self.assertFalse(left.extends(right))
        other = Interner()
        for word in ("fn", "le", "t{"):            # same bytes, different boundaries
            other.intern(word)
        self.assertFalse(other.extends(base))
        for symbols in (base, left, right):
            self.assert_flat_storage_matches(symbols)

    def test_hash_index_catches_up_before_a_flat_lookup(self):
        symbols = Interner()
        for word in ("a", "b"):
            symbols.intern(word)
        self.assertEqual(len(symbols.index), 0)
        early = symbols.clone()
        self.assertEqual(symbols.find_bytes(b"b"), 1)
        self.assertEqual(len(symbols.index), 2)
        symbols.intern("c")
        late = symbols.clone()
        self.assertEqual((len(symbols.index), len(late.index), len(early.index)), (2, 2, 0))
        self.assertEqual((symbols.find_bytes(b"c"), late.find_bytes(b"c"), early.find_bytes(b"c")), (2, 2, NO_ID))
        self.assertEqual(early.find_bytes(b"a"), 0)
        for table in (symbols, late, early):
            self.assert_flat_storage_matches(table)

    def test_invalid_ids_and_unencodable_text_are_rejected(self):
        symbols = Interner()
        symbols.intern("a")
        for bad in (-1, 1, NO_ID, True, "a"):
            with self.subTest(bad=bad), self.assertRaises(IndexError):
                symbols.data_of(bad)
        for bad in (-1, 1, "a"):
            with self.subTest(bad=bad), self.assertRaises(IndexError):
                symbols.text(bad)
        with self.assertRaises(UnicodeEncodeError):
            symbols.intern(chr(0xD800))
        self.assertEqual(len(symbols), 1)
        self.assert_flat_storage_matches(symbols)


class BitSetTests(unittest.TestCase):
    SIZES = (0, 1, 63, 64, 65, 200)

    @staticmethod
    def make(size, members):
        bits = BitSet(size)
        for member in members:
            bits.add(member)
        return bits

    def test_membership_and_ordering(self):
        bits = BitSet(130)
        self.assertEqual((len(bits), list(bits)), (0, []))
        for member in (129, 0, 64, 63, 5):
            self.assertTrue(bits.add(member))
        self.assertFalse(bits.add(64))
        self.assertEqual(list(bits), [0, 5, 63, 64, 129])
        self.assertEqual(len(bits), 5)
        self.assertIn(63, bits)
        for absent in (1, 130, -1, "5", 2**40):
            self.assertNotIn(absent, bits)
        self.assertTrue(bits.discard(63))
        self.assertFalse(bits.discard(63))
        self.assertEqual(list(bits), [0, 5, 64, 129])
        self.assertEqual(len(bits.words), 3)

    def test_out_of_range_bits_are_rejected(self):
        bits = BitSet(64)
        for bad in (64, -1, 2**32, 1.0, True):
            with self.subTest(bad=bad):
                with self.assertRaises(IndexError):
                    bits.add(bad)
                with self.assertRaises(IndexError):
                    bits.discard(bad)
        self.assertEqual(list(bits), [])
        for bad in (-1, 2**32, "8"):
            with self.subTest(size=bad), self.assertRaises(ValueError):
                BitSet(bad)

    def test_algebra_matches_python_sets_and_reports_change(self):
        rng = random.Random(7)
        operations = (("union_with", set.__or__), ("intersect_with", set.__and__),
                      ("difference_with", set.__sub__))
        for size in self.SIZES:
            for _ in range(40):
                left = {i for i in range(size) if rng.random() < 0.4}
                right = {i for i in range(size) if rng.random() < 0.4}
                for name, model in operations:
                    with self.subTest(size=size, operation=name):
                        bits, other = self.make(size, left), self.make(size, right)
                        expected = model(left, right)
                        self.assertEqual(getattr(bits, name)(other), expected != left)
                        self.assertEqual(list(bits), sorted(expected))
                        self.assertEqual(list(other), sorted(right))
                        self.assertFalse(getattr(bits, name)(other))     # fixed point

    def test_operands_must_have_the_same_size(self):
        bits = BitSet(64)
        for other in (BitSet(65), BitSet(0), {1}, 1):
            for name in ("union_with", "intersect_with", "difference_with"):
                with self.subTest(other=other, name=name), self.assertRaises(ValueError):
                    getattr(bits, name)(other)

    def test_copy_clear_and_equality(self):
        bits = self.make(100, (1, 99))
        other = bits.copy()
        self.assertEqual(bits, other)
        other.add(50)
        self.assertNotEqual(bits, other)
        self.assertEqual(list(bits), [1, 99])
        other.clear()
        self.assertEqual((list(other), len(other.words)), ([], 2))
        self.assertNotEqual(BitSet(64), BitSet(65))
        self.assertNotEqual(bits, {1, 99})
        with self.assertRaises(TypeError):
            hash(bits)
        self.assertEqual(repr(bits), "BitSet(100, [1, 99])")


if __name__ == "__main__":
    unittest.main()
