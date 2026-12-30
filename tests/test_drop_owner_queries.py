"""Last-use planning shares ownership answers only within the current program."""
from collections import Counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Ty
from crank_lang.semantics import liveness


def plan(records, types, count):
    functions, info = {}, {}
    for i in range(count):
        fields = []
        for ty in types:
            identity = len(info)
            name = f"v{identity}"
            info[identity] = {"name": name, "type": ty}
            fields.append(Node("bind", None, name, attrs={"binding": identity, "resolved": ty}))
        parameter, local, *others = fields
        parameter.attrs.update(type=types[0], mutable=False)
        body = [local, Node("destructure", None, attrs={"bindings": others})]
        functions[i] = Node("fn", None, children=body, attrs={"params": [parameter]})
    ir = SimpleNamespace(records=records, binding_info=info, functions=functions, analysis_stats={})
    dropped = []
    liveness.insert_last_use_drops(ir, record=lambda node, identity: dropped.append(identity))
    return dropped


class OwnerQueries(unittest.TestCase):
    def test_share_positive_and_negative_answers_per_pass(self):
        pack, plain = Ty("Pack"), Ty("Plain")
        records = {"Pack": Node("type", None, attrs={"drop": True}),
                   "Plain": Node("type", None)}
        types = [pack, plain, pack, plain]
        with patch.object(liveness, "owns", wraps=liveness.owns) as lookup:
            dropped = plan(records, types, 32)
            self.assertEqual(dropped, list(range(0, 128, 2)))
            self.assertEqual(Counter(call.args[0] for call in lookup.call_args_list),
                             Counter([pack, plain]))
        records["Pack"].attrs.clear()
        records["Plain"].attrs["drop"] = True
        self.assertEqual(plan(records, types, 1), [1, 3])

    def test_element_types_do_not_collide_by_name(self):
        owner = Ty("buffer", Ty("u8"))
        types = [Ty("array", owner, 2), Ty("array", Ty("bool"), 2),
                 Ty("slice", owner), Ty("u32", owner, "id"), Ty("array", owner, 3)]
        self.assertEqual(plan({}, types, 1), [0, 4])
