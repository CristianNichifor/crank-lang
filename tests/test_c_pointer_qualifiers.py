"""Check both sides of the C pointer mapping without Clang or a linker."""
import unittest

from crank_lang.frontend.c_interop import C_CHAR, c_type_name
from crank_lang.frontend.frontend import Ty
from crank_lang.tooling.bindgen import Header


def pointer(name, inner):
    return Ty(name, args=(inner,))


class PointerQualifiers(unittest.TestCase):
    def test_const_applies_to_the_immediate_pointee(self):
        header = Header({}, 'api.h')
        for outer, inner, spelling in (
            ('NullableMutPtr', 'NullableMutPtr', 'char * *'),
            ('NullableMutPtr', 'NullablePtr', 'const char * *'),  # sqlite3_prepare_v2 tail
            ('NullablePtr', 'NullableMutPtr', 'char * const *'),
            ('NullablePtr', 'NullablePtr', 'const char * const *'),
        ):
            with self.subTest(spelling=spelling):
                self.assertEqual(header.type(spelling, 'parameter'), f'{outer}({inner}(c.Char))')
                ty = pointer(outer, pointer(inner, Ty(C_CHAR)))
                self.assertEqual(c_type_name(ty, None), spelling)

    def test_deep_record_pointer_preserves_each_level(self):
        db = pointer('NullableMutPtr', Ty('sqlite3'))
        slot = pointer('MutPtr', db)
        self.assertEqual(c_type_name(slot, None), 'struct sqlite3 * *')
        self.assertEqual(c_type_name(pointer('Ptr', slot), None), 'struct sqlite3 * * const *')

    def test_const_in_a_qualifier_list_or_typedef(self):
        aliases = [('Byte', 'const char'), ('Letter', 'Byte'), ('Text', 'const char *'),
                   ('FixedText', 'Text const')]
        tree = {'inner': [{'kind': 'TypedefDecl', 'name': name, 'type': {'qualType': ty}}
                          for name, ty in aliases]}
        header = Header(tree, 'api.h')
        for spelling, expected in (
            ('char *const restrict *', 'NullablePtr(NullableMutPtr(c.Char))'),
            ('Letter *', 'NullablePtr(c.Char)'),
            ('Text *', 'NullableMutPtr(NullablePtr(c.Char))'),
            ('FixedText *', 'NullablePtr(NullablePtr(c.Char))'),
        ):
            with self.subTest(spelling=spelling):
                self.assertEqual(header.type(spelling, 'parameter'), expected)
