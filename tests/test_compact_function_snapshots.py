"""Producer snapshots retain compact records and expand the public graph on inspection."""
import copy
from dataclasses import FrozenInstanceError, fields, replace
import gc
import marshal
from pathlib import Path
import threading
import tracemalloc
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir import immutable_ir
from crank_lang.ir.immutable_ir import (FrozenNode, FunctionSnapshot, Handle, SnapshotError,
                                        _Builder, _CheckedGeneration, _ImageBuilder,
                                        _freeze_functions_verified, _function_capture_inputs,
                                        _image_payload, _validate_records, thaw_function,
                                        thaw_function_with_context)
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]


def materialized(snapshot):
    """Whether the graph slot is filled, without filling it."""
    try:
        object.__getattribute__(snapshot, "graph")
    except AttributeError:
        return False
    return True


def reference_snapshot(ir, name):
    """The eager definition: one public record per object, built by _Builder."""
    builder = _Builder()
    roots = [builder.encode(value) for value in _function_capture_inputs(ir, name)]
    return FunctionSnapshot(name, *roots, tuple(builder.graph))


def reference_payload(*values):
    builder = _ImageBuilder()
    roots = tuple(builder.encode(value) for value in values)
    return marshal.dumps((roots, builder.graph))


def shape(*values):
    return immutable_ir._encode_image(values)


def parts(snapshot):
    return tuple(getattr(snapshot, item.name) for item in fields(snapshot))


class CompactSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(
            ROOT / "tests/pass/traits-derived-order.crk")
        assert diagnostics == []
        cls.ir = lower(checker, stable_bindings=True)

    def freeze(self, name):
        return _freeze_functions_verified(self.ir, (name,))[0]

    def largest(self):
        return max(self.ir.functions,
                   key=lambda name: len(_ImageBuilder.capture(self.ir.functions[name])))

    def test_real_functions_match_the_reference_payload_graph_and_thaw(self):
        for name in self.ir.functions:
            with self.subTest(function=name):
                inputs = _function_capture_inputs(self.ir, name)
                expected = reference_snapshot(self.ir, name)
                for snapshot in (self.freeze(name), _CheckedGeneration(self.ir, name).snapshot()):
                    self.assertIs(type(snapshot), FunctionSnapshot)
                    self.assertEqual(_image_payload(snapshot._image), reference_payload(*inputs))
                    thawed = thaw_function_with_context(snapshot)
                    self.assertFalse(materialized(snapshot))
                    self.assertEqual(shape(*thawed), shape(*inputs))
                    self.assertEqual(shape(*thawed), shape(*thaw_function_with_context(expected)))
                    self.assertEqual(parts(snapshot), parts(expected))
                    self.assertIs(snapshot.graph, snapshot.graph)

    def test_retained_snapshots_are_a_small_fraction_of_their_graphs(self):
        names = tuple(self.ir.functions)

        def retained(build):
            gc.collect()
            tracemalloc.start()
            try:
                held = build()
                gc.collect()
                return tracemalloc.get_traced_memory()[0], held
            finally:
                tracemalloc.stop()

        # Let the IR publish its state dicts before anything is measured.
        self.freeze(names[0])
        for name in names:
            _function_capture_inputs(self.ir, name)
            self.freeze(name)
        compact, held = retained(lambda: _freeze_functions_verified(self.ir, names))
        eager, _ = retained(lambda: [reference_snapshot(self.ir, name) for name in names])
        self.assertFalse(any(map(materialized, held)))
        self.assertLess(compact * 8, eager)

    def test_state_aliases_survive_in_either_visit_order(self):
        token = Token("name", "x", 3, 4, 2, 7, "a.crk")
        leaf = Node("name", token, "x")
        for attrs in ({"before": vars(token), "leaf": leaf}, {"leaf": leaf, "after": vars(token)}):
            with self.subTest(attrs=tuple(attrs)):
                root = {"attrs": attrs, "again": [leaf, leaf.attrs]}
                image = _ImageBuilder.capture(root)
                self.assertEqual(_image_payload(image), reference_payload(root))
                body = immutable_ir._thaw_lowered_body(image)
                state = body["attrs"].get("before", body["attrs"].get("after"))
                self.assertIs(state, vars(body["attrs"]["leaf"].token))
                self.assertIs(body["again"][0], body["attrs"]["leaf"])
                self.assertIs(body["again"][1], body["again"][0].attrs)

    def test_cycles_through_record_state_are_rejected(self):
        token = Token("name", "x", 0, 1, 1, 1)
        through_state, through_node = Node("name", token), Node("name", token)
        through_state.attrs["state"] = vars(through_state)
        through_node.attrs["nested"] = [{"node": through_node}]
        for node in (through_state, through_node):
            for value in (node, vars(node), [node]):
                with self.subTest(value=type(value).__name__):
                    with self.assertRaisesRegex(SnapshotError, "Cyclic"):
                        _ImageBuilder.capture(value)

    def test_thaws_share_nothing_and_keep_aliases_between_function_and_context(self):
        name = self.largest()
        with patch.dict(self.ir.functions[name].attrs, {"return_origins": [0]}):
            snapshot = self.freeze(name)
        first, second = (thaw_function_with_context(snapshot) for _ in range(2))
        for function, _, summaries in (first, second):
            self.assertIs(summaries["return_origins"], function.attrs["return_origins"])
        self.assertIsNot(first[0].attrs, second[0].attrs)
        expected = shape(thaw_function(snapshot))
        first[0].attrs.clear()
        first[0].children.clear()
        first[1].clear()
        self.assertEqual(shape(second[0]), expected)
        self.assertEqual(shape(thaw_function(snapshot)), expected)

    def test_snapshot_objects_keep_their_frozen_dataclass_behavior(self):
        name = self.largest()
        snapshot = self.freeze(name)
        with self.assertRaises(FrozenInstanceError):
            snapshot.graph = ()
        image = snapshot._image
        # CPython rejects names outside the field list with either error here.
        with self.assertRaises((AttributeError, TypeError)):
            snapshot._image = b""
        self.assertIs(snapshot._image, image)
        with self.assertRaises(AttributeError):
            snapshot.missing
        self.assertFalse(hasattr(snapshot, "__dict__"))
        self.assertFalse(materialized(snapshot))
        renamed, copied = replace(snapshot, name="renamed"), copy.copy(self.freeze(name))
        self.assertEqual(parts(renamed)[1:], parts(snapshot)[1:])
        with self.assertRaisesRegex(SnapshotError, "named function"):
            thaw_function(renamed)
        self.assertEqual(parts(copied), parts(snapshot))
        self.assertEqual(shape(thaw_function(copied)), shape(self.ir.functions[name]))
        self.assertIs(type(snapshot.resolve(snapshot.root)), FrozenNode)
        with self.assertRaises(SnapshotError):
            snapshot.resolve(Handle(len(snapshot.graph)))

    def test_concurrent_inspection_publishes_one_validated_graph(self):
        snapshot = self.freeze(self.largest())
        gate, seen = threading.Barrier(4), []

        def inspect():
            gate.wait()
            seen.append(snapshot.graph)

        workers = [threading.Thread(target=inspect) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(len(seen), 4)
        self.assertTrue(all(graph is snapshot.graph for graph in seen))

    def test_failed_validation_publishes_nothing(self):
        snapshot = self.freeze(self.largest())
        with patch.object(FunctionSnapshot, "__post_init__", side_effect=SnapshotError("rejected")):
            with self.assertRaisesRegex(SnapshotError, "rejected"):
                snapshot.graph
        self.assertFalse(materialized(snapshot))
        damaged = self.freeze(self.largest())
        object.__setattr__(damaged, "_image", damaged._image[:-1])
        for inspect in (thaw_function, thaw_function_with_context, lambda item: item.graph):
            with self.assertRaisesRegex(SnapshotError, "damaged"):
                inspect(damaged)
        self.assertTrue(snapshot.graph)

    def test_compact_records_receive_every_structural_check(self):
        mapping, node = (4, ()), (0, (1,))
        good = [node, mapping, mapping]
        roots = ((0,), (1,), (2,))
        _validate_records(roots, good)
        rejected = {
            "state is not a mapping": (roots, [(0, (3,)), mapping, mapping, (5, "list", ())]),
            "state handle outside": (roots, [(0, (9,)), mapping, mapping]),
            "negative handle": (roots, [(0, (-1,)), mapping, mapping]),
            "atom state": (roots, [(0, None), mapping, mapping]),
            "boolean handle": (roots, [(0, (True,)), mapping, mapping]),
            "key outside": (roots, [node, (4, (((9,), 1),)), mapping]),
            "value outside": (roots, [node, (4, ((1, (9,)),)), mapping]),
            "short pair": (roots, [node, (4, ((1,),)), mapping]),
            "list of pairs": (roots, [node, (4, []), mapping]),
            "sequence kind": (roots, [*good, (5, "set", ())]),
            "sequence payload": (roots, [*good, (5, "list", [])]),
            "sequence edge": (roots, [*good, (5, "list", ((9,),))]),
            "unsupported edge": (roots, [*good, (5, "list", (1j,))]),
            "set kind": (roots, [*good, (6, "list", frozenset())]),
            "set payload": (roots, [*good, (6, "set", ())]),
            "set edge": (roots, [*good, (6, "set", frozenset({(9,)}))]),
            "unknown tag": (roots, [*good, (7, ())]),
            "negative tag": (roots, [*good, (-1, (1,))]),
            "missing record": (roots, [*good, None]),
            "root is not a node": (((1,), (1,), (2,)), good),
            "bindings are not a mapping": (((0,), (0,), (2,)), good),
            "summaries are not a mapping": (((0,), (1,), (0,)), good),
            "atom root": ((None, (1,), (2,)), good),
        }
        for label, (handles, records) in rejected.items():
            with self.subTest(label):
                with self.assertRaises((SnapshotError, TypeError)):
                    _validate_records(handles, records)

    def test_both_producers_validate_before_returning(self):
        name = self.largest()
        generation = _CheckedGeneration(self.ir, name)
        with patch.object(immutable_ir, "_validate_records", side_effect=SnapshotError("checked")):
            with self.assertRaisesRegex(SnapshotError, "checked"):
                self.freeze(name)
            with self.assertRaisesRegex(SnapshotError, "checked"):
                generation.snapshot()
        self.assertIs(generation.snapshot(), generation.snapshot())

    def test_image_bytes_do_not_depend_on_collection_timing(self):
        name = self.largest()
        pack, enabled = immutable_ir._pack_image, gc.isenabled()

        def collect_then_pack(roots, records):
            gc.collect()
            return pack(roots, records)

        gc.disable()
        try:
            expected = self.freeze(name)._image
            with patch.object(immutable_ir, "_pack_image", collect_then_pack):
                self.assertEqual(self.freeze(name)._image, expected)
            gc.enable()
            self.assertEqual(self.freeze(name)._image, expected)
            self.assertEqual(_CheckedGeneration(self.ir, name)._image, expected)
        finally:
            (gc.enable if enabled else gc.disable)()


if __name__ == "__main__":
    unittest.main()
