"""Opt-in producer-stamped declaration, instance, and binding identities."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental.semantic_identity import build_module_identity
from crank_lang.frontend.frontend import Parser


class StableFunctionIdentityTests(unittest.TestCase):
    def loader(self, path):
        loader = ModuleLoader(stable_identities=True)
        program, checker, diagnostics, _ = loader.load(path)
        self.assertEqual(diagnostics, [], [item.message for item in diagnostics])
        return loader, program, checker

    @staticmethod
    def by_source_id(functions, name):
        return [function for function in functions.values()
                if function.attrs.get("source_declaration_id")
                and function.attrs["source_declaration_id"][3] == name]

    def test_declaration_ids_and_binding_ids_ignore_unrelated_insertions(self):
        first = '''
            fn target(seed:i32)->i32 {
                let value = seed
                if seed > 0 { let value = seed + 1 }
                return value
            }
            fn main()->i32 { return target(4) }
        '''
        changed = '''
            fn unrelated()->i32 { return 99 }
            fn target(seed:i32)->i32 {
                let value = seed
                if seed > 0 { let value = seed + 1 }
                return value
            }
            fn main()->i32 { return target(4) }
        '''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            observed = []
            for source in (first, changed):
                path.write_text(source)
                _, _, checker = self.loader(path)
                ir = lower(checker, stable_bindings=True)
                target, = self.by_source_id(ir.functions, "target")
                bindings = tuple(
                    (identity, info["name"], info["local_ordinal"],
                     info["function_instance_id"])
                    for identity, info in ir.binding_info.items()
                    if info.get("function_instance_id") == target.attrs["function_instance_id"])
                observed.append((target.attrs["source_declaration_id"],
                                 target.attrs["function_instance_id"], bindings))
            self.assertEqual(observed[0], observed[1])
            ids = [binding[0] for binding in observed[0][2]]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual([ordinal for _, _, ordinal, _ in observed[0][2]],
                             list(range(len(ids))))

    def test_shadowed_locals_have_distinct_stable_ids(self):
        source = '''
            fn target(seed:i32)->i32 {
                let value = seed
                if seed > 0 { let value = seed + 1 }
                return value
            }
            fn main()->i32 { return target(4) }
        '''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            _, _, checker = self.loader(path)
            ir = lower(checker, stable_bindings=True)
            target, = self.by_source_id(ir.functions, "target")
            target_identity = target.attrs["function_instance_id"]
            values = [identity for identity, info in ir.binding_info.items()
                      if info["function_instance_id"] == target_identity
                      and info["name"] == "value"]
            self.assertEqual(len(values), 2)
            self.assertNotEqual(values[0], values[1])
            self.assertEqual(sorted(info["local_ordinal"] for identity, info in ir.binding_info.items()
                                     if identity in values), [1, 2])

    def test_generic_instances_use_substitution_not_specialization_order(self):
        source = '''
            fn identity(comptime T:Type, value:T)->T { return value }
            fn main()->i32 { return identity(i32,1) + identity(u32,2) as i32 }
        '''
        changed = '''
            fn unrelated()->i32 { return 8 }
            fn identity(comptime T:Type, value:T)->T { return value }
            fn main()->i32 { return identity(i32,1) + identity(u32,2) as i32 }
        '''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            identities = []
            bindings = []
            for text in (source, changed):
                path.write_text(text)
                _, _, checker = self.loader(path)
                ir = lower(checker, stable_bindings=True)
                instances = self.by_source_id(ir.functions, "identity")
                identities.append(tuple(sorted(
                    (fn.attrs["function_instance_id"], fn.attrs["source_body_sha256"])
                    for fn in instances)))
                bindings.append(tuple(sorted(
                    (info["function_instance_id"], info["local_ordinal"], identity)
                    for identity, info in ir.binding_info.items()
                    if info.get("function_instance_id") in {item[0] for item in identities[-1]})))
            self.assertEqual(identities[0], identities[1])
            self.assertEqual(bindings[0], bindings[1])
            self.assertEqual(len({identity for identity, _ in identities[0]}), 2)

    def test_import_order_and_nominal_substitution_do_not_use_module_ordinals(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lib = root / "lib.crk"
            other = root / "other.crk"
            entry = root / "main.crk"
            lib.write_text('''
                export type Pair { value:i32 }
                export fn identity(comptime T:Type, value:T)->T { return value }
            ''')
            other.write_text('export fn unused()->i32 { return 3 }')
            sources = (
                '''import lib.{Pair,identity}
                   import other.{unused}
                   fn main()->i32 {
                       let pair = identity(Pair,Pair{value:7})
                       return pair.value
                   }''',
                '''import other.{unused}
                   import lib.{Pair,identity}
                   fn main()->i32 {
                       let pair = identity(Pair,Pair{value:7})
                       return pair.value
                   }''',
            )
            observed = []
            for source in sources:
                entry.write_text(source)
                _, _, checker = self.loader(entry)
                ir = lower(checker, stable_bindings=True)
                instance, = self.by_source_id(ir.functions, "identity")
                main, = self.by_source_id(ir.functions, "main")
                observed.append((instance.attrs["function_instance_id"],
                                 instance.attrs["source_declaration_id"],
                                 main.attrs["function_instance_id"],
                                 tuple((identity, info["local_ordinal"])
                                       for identity, info in ir.binding_info.items()
                                       if info.get("function_instance_id") ==
                                       main.attrs["function_instance_id"])))
            self.assertEqual(observed[0], observed[1])

    def test_location_revision_is_per_declaration_and_separate_from_body(self):
        first = '''
            fn stable(value:i32)->i32 { return value }
            fn sibling()->i32 { return 1 }
        '''
        sibling_changed = first.replace("return 1", "return 2")
        shifted = "// inserted before the declaration\n" + first
        identities = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            for source in (first, sibling_changed, shifted):
                path.write_text(source)
                loader = ModuleLoader(stable_identities=True)
                _, checker, diagnostics, _ = loader.load(path)
                self.assertEqual(diagnostics, [])
                declaration = next(item for item in loader.module_identities[str(path.resolve())].declarations
                                   if item.declaration_id.name == "stable")
                fn = next(node for node in checker.functions.values()
                          if node.attrs["source_declaration_id"][3] == "stable")
                identities.append((fn.attrs["source_declaration_id"],
                                   fn.attrs["source_body_sha256"],
                                   fn.attrs["source_location_sha256"],
                                   declaration.diagnostic_revision_sha256))
        self.assertEqual(identities[0][0:3], identities[1][0:3])
        self.assertNotEqual(identities[0][3], identities[1][3])
        self.assertEqual(identities[0][0:2], identities[2][0:2])
        self.assertNotEqual(identities[0][2], identities[2][2])
        self.assertNotEqual(identities[0][3], identities[2][3])

    def test_duplicate_declarations_are_ambiguous_and_default_loader_unstamped(self):
        source = "fn duplicate()->i32{return 1} fn duplicate()->i32{return 2}"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            program = ModuleLoader(stable_identities=True).discover(path)
            duplicate_ids = [node.attrs["source_declaration_id"]
                             for node in program.children if node.kind == "fn"]
            self.assertEqual(duplicate_ids, [None, None])
            ordinary = ModuleLoader().discover(path)
            self.assertTrue(all("source_declaration_id" not in node.attrs
                                for node in ordinary.children if node.kind == "fn"))

    def test_stable_path_uses_parser_tokens_without_relexing(self):
        source = "fn value()->i32{return 1}"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            from crank_lang.incremental.semantic_identity import lex as identity_lex
            from unittest.mock import patch
            with patch("crank_lang.incremental.semantic_identity.lex", side_effect=AssertionError("relexed")):
                loader = ModuleLoader(stable_identities=True)
                _, _, diagnostics, _ = loader.load(path)
            self.assertEqual(diagnostics, [])

    def test_nested_unresolved_nominal_substitution_fails_closed(self):
        from crank_lang.frontend.frontend import Ty
        from crank_lang.incremental.semantic_identity import canonical_substitution

        self.assertIsNone(canonical_substitution(Ty("Buffer", elem=Ty("unknown_record"))))
        self.assertIsNone(canonical_substitution(Ty("Container", args=(Ty("unknown_record"),))))


if __name__ == "__main__":
    unittest.main()
