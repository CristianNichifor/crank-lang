"""A store through a teed address keeps and fills cells as one through a read local does."""
import unittest

from crank_lang.backends.shared.wasm_binary import OP, const, local_get, local_set, local_tee, memory_op
from crank_lang.backends.direct_wasm.wasm_cells import reuse_cells

IF, END, DROP = b"\x04\x40", b"\x0b", b"\x1a"
ADD = OP["i32.add"]
FIRST = 8  # the index of the first local the pass adds
VALUE = const(5, "i64")


def arity(index):
    return 0, 0


def load(base, offset=0, name="i64.load"):
    return local_get(base) + memory_op(name, offset=offset)


def field(base, offset, name):
    """The address of a field of base, kept in the local name."""
    return local_get(base) + const(offset, "i32") + ADD + local_tee(name)


def write(address, value=VALUE, offset=0, name="i64.store"):
    return address + value + memory_op(name, offset=offset)


class TeedStoreAddress(unittest.TestCase):
    def kept(self, code):
        self.assertEqual(reuse_cells(code, FIRST, arity), (code, ()))

    def test_explicit_memory_index_leaves_the_body_intact(self):
        code = bytes.fromhex("20 00 28 42 00 00 1a 0b")
        self.assertEqual(reuse_cells(code, FIRST), (code, ()))

    def test_the_stored_value_is_read_back_through_the_teed_local(self):
        address = field(0, 8, 1)
        self.assertEqual(reuse_cells(write(address) + load(1) + DROP, FIRST, arity),
                         (address + VALUE + local_tee(FIRST) + memory_op("i64.store") + local_get(FIRST) + DROP,
                          ("i64",)))
        # The same cell under the name of its base.
        self.assertEqual(reuse_cells(write(address) + load(0, 8) + DROP, FIRST, arity),
                         (address + VALUE + local_tee(FIRST) + memory_op("i64.store") + local_get(FIRST) + DROP,
                          ("i64",)))

    def test_other_bytes_of_the_same_base_stay_known(self):
        stored = write(field(0, 8, 1))
        self.assertEqual(reuse_cells(load(0) + DROP + stored + load(0) + DROP, FIRST, arity),
                         (load(0) + local_tee(FIRST) + DROP + stored + local_get(FIRST) + DROP, ("i64",)))

    def test_a_local_advanced_in_place_gives_only_the_new_cell(self):
        address = field(1, 8, 1)
        self.assertEqual(reuse_cells(load(1) + DROP + write(address) + load(1) + DROP, FIRST, arity),
                         (load(1) + DROP + address + VALUE + local_tee(FIRST) + memory_op("i64.store")
                          + local_get(FIRST) + DROP, ("i64",)))

    def test_overlapping_bytes_are_read_again(self):
        self.kept(load(0) + DROP + write(field(0, 4, 1)) + load(0) + DROP)
        self.kept(load(0, 8) + DROP + write(field(0, 4, 1), offset=8) + load(0, 8) + DROP)

    def test_a_cell_of_another_local_is_read_again(self):
        self.kept(load(2) + DROP + write(field(0, 8, 1)) + load(2) + DROP)
        self.kept(load(2) + DROP + write(local_get(0) + local_tee(1)) + load(2) + DROP)

    def test_a_write_of_the_local_before_the_store_ends_every_cell(self):
        moved = const(7, "i32") + local_set(1) + VALUE
        self.kept(load(3) + DROP + write(field(0, 8, 1), moved) + load(3) + DROP + load(1) + DROP)
        self.kept(load(0) + DROP + write(field(0, 8, 1), moved) + load(0) + DROP + load(0, 8) + DROP)

    def test_a_write_of_the_base_after_the_store_ends_the_cell(self):
        self.kept(write(field(0, 8, 1)) + const(7, "i32") + local_set(0) + load(0, 8) + DROP)
        self.kept(write(field(0, 8, 1)) + const(7, "i32") + local_set(1) + load(1) + DROP)

    def test_only_a_load_of_the_same_type_and_width_reads_it_back(self):
        narrow = write(field(0, 8, 1), const(5, "i32"), name="i32.store")
        self.kept(narrow + load(1) + DROP)
        self.kept(write(field(0, 8, 1)) + load(1, name="i32.load") + DROP)
        self.kept(write(field(0, 8, 1)) + load(1, 4) + DROP)

    def test_a_store_on_one_path_does_not_leave_it(self):
        self.kept(local_get(3) + IF + write(field(0, 8, 1)) + END + load(1) + DROP)
        self.kept(local_get(3) + IF + write(field(0, 8, 1)) + END + load(0, 8) + DROP)
        self.kept(load(0) + DROP + local_get(3) + IF + write(field(0, 0, 1)) + END + load(0) + DROP)

    def test_an_address_that_is_not_a_local_still_ends_every_cell(self):
        computed = local_get(0) + const(8, "i32") + ADD
        self.kept(load(0) + DROP + write(computed) + load(0) + DROP)


if __name__ == "__main__":
    unittest.main()
