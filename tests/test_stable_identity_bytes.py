"""Stable identity bytes and validation are fixed across serializer changes.

The pinned digests were produced by the module at 4e9840d7. A faster encoding
or validation path must reproduce them exactly: they are reuse and
invalidation inputs, so a silent change would discard or wrongly keep work.
"""
import json
import unittest
from hashlib import sha256
from pathlib import Path

from crank_lang.frontend.frontend import Ty
from crank_lang.frontend.modules import _parse_module
from crank_lang.incremental import semantic_identity
from crank_lang.incremental.semantic_identity import (
    FORMAT, DeclarationId, DeclarationIdentity, ModuleIdentity, build_module_identity,
    function_instance_id)

# An absolute path that never exists, so identities do not depend on the checkout.
PATH = Path('/a296-identity-fixture/lib.crk')
SOURCE = '''// leading comment
type Point { x: i32, y: i32 }
enum Colour { Red, Green }
error Problem { Empty = "empty \\u00e9 input" }
pub fn area(p: Point) -> i32 { return p.x * p.y }
export fn twice(n: i32) -> i32 {
    // "caf\u00e9" is not ASCII and must be escaped the same way
    let text = "caf\u00e9 \\"quoted\\""
    return n + n
}
pub(package) fn hidden(values: [4]i32) -> i32 { return values[0] }
fn same() -> i32 { return 1 }
fn same() -> i32 { return 2 }
test "arithmetic holds" { assert_equal(twice(2), 4) }
'''
HASH_INPUTS = (
    (FORMAT, 'fn', 'signature', (('ident', 'caf\u00e9'), ('str', '"a\\"b\\\\\n\t\x00\x7f"'), ('op', '<'))),
    (FORMAT, 'fn', 'body', ()),
    ('/tmp/\U0001f600.crk', 'a' * 64, 0, 12, 1, 1),
    [1, -2, True, False, None, 'x', ['nested', ('tuple',)]],
    'bare \u2028 string',
)
# (source, aggregate signature, aggregate body)
MODULE = (
    'c2d06e0797d8ffd40c94e07ca93968deb03e1627ffe02b0534f5b5b12bae55c2',
    'd329be766400f268df4ea1cf471020b6c61cd0e15211a69c32675c46277254c2',
    '4f979ba5ea3b6942abb1c6e740475dd22c9f0d35a6e28e742a653dafe4321ce5',
)
# (kind, name, occurrence, ambiguous, signature, body, spelling, start, end, line, column)
DECLARATIONS = (
    ('type', 'Point', 0, False,
     'e50ee9cdb611473665d20b04c8ccaecd03cec43a080b17b1b8e8e5f225d4c0bc',
     '446c90de251e6b4bb66835d3b10a63c3c8262cf99489abfbf97c927d07d4ca8c',
     'fc7297cad43fcb28355d26fa587352186c36fae3910633cc7cbee6ae87646091',
     19, 48, 2, 1),
    ('enum', 'Colour', 0, False,
     '446e7cf3386436c2936376b0a79700aff5bb75763e7ef8b0c60b182156e1e955',
     '3695409028ebbc5b2d76a300c122eb71b65f3af133687d33b578990991bcf7bc',
     'cb5829c9418fb6fc2cc06f65f1f182e55b6554415e7f5c92ff75275bd7cfc0a2',
     49, 75, 3, 1),
    ('enum', 'Problem', 0, False,
     '6b8c23a07ec74332fdfe648a5f6329d169e8e07e663695ed229ae705e307f57e',
     '3695409028ebbc5b2d76a300c122eb71b65f3af133687d33b578990991bcf7bc',
     'ad95642ca7d0c21bdc05fc7a36a0df432d07290f177cd1a5bb485b454a5e71c8',
     76, 122, 4, 1),
    ('fn', 'area', 0, False,
     '2dbcc1a48b0932afb2fa489c203267e62cf88fa8cc3fcac140f634adaef4eb1e',
     'bdb59bb79dc5a5aede3255f9a463d937a826bb7fe4f20b4cc866e4c7303550ad',
     '30d9d30acb5c006c17a133c2a9c8f677fe7ad608c404ecc2fee7fcb05f60cc63',
     123, 172, 5, 1),
    ('fn', 'twice', 0, False,
     'fe303fa251300260d7911290e6273f4d86715764b8aa83a097a04ae8d0f94d49',
     '48acbffd2c0e2a3ed68e7072e02276d26dd573d8d0b7f007ce8b913983ced538',
     '055c84abbfc94fee8f3376586dc219f1fa81d97da1f3fdcaf90ab89a520ae658',
     173, 317, 6, 1),
    ('fn', 'hidden', 0, False,
     '124b8cae7a3993e6d3f25059357f0bf0fbf7f8d2b5a46e8c837ce84b6e82322e',
     '15493a4e03467a417c808f79c5680fa4b52af8080d7ff6f240e7e94cce80afbe',
     'b5a9706e2f712bbd1f54a0bf33e1a6f41966874421a42d3c0602aaeccbd9fd32',
     318, 384, 11, 1),
    ('fn', 'same', 0, True,
     '2f82fa1c1b78a1e795af4a8acd1bc800b6e909c37f5e957833f37142d53bd339',
     'f46cf2dbe10c125b0d208b0ce464598b3b58ceb36b2a718e105250281348ca9d',
     '1e3cafe0457bc17ef685f7684696d04f550b2f7642c5452a9fe3356e2c873e15',
     385, 414, 12, 1),
    ('fn', 'same', 1, True,
     '2f82fa1c1b78a1e795af4a8acd1bc800b6e909c37f5e957833f37142d53bd339',
     'cc39d1afea892f61698bf91e18b05935244a24c46ad7ec89610b38a10d966025',
     '9c1b79892635a6d0c592c8d6fc88aca710a1e55ad618f99770eba540f08247d8',
     415, 444, 13, 1),
    ('test', 'arithmetic holds', 0, False,
     '80afe55cd5979e468985402edad8e6fb419c2c720d1db9f38c53a3ffd998dc9f',
     '0851a6c6bf726510223b8ca56f1d730a4a64c8dd3544f2d830b1db06dbf02d08',
     'f8467c08a18507ca84011fc6b29239c7923388c8328c8e419c123cf65a7d666d',
     445, 498, 14, 1),
)
HASHES = (
    '3516f12e268186c564064f1b1f749c452dfe153aab85032a4ed693109f11904c',
    'ea3dc3a12b7f445db49caba68656ef8e2c3399ec5c6a10e68b27ca1d094cb123',
    'bb8252e3682e517bfbe628b8857b50ac8fdada6b9c9fe79dcb206ac439eb56c8',
    'eddec2e407db03a8f09f49b349164d2dded979aec481dd5d4f2f77eae3bcb426',
    '62146a391a9dcd2d7d7ce596efb2c1b315c9bcef9759539a588f67fa07797b5b',
)


def reference_hash(value):
    """The serialization contract, written independently of the module."""
    text = json.dumps(value, separators=(',', ':'), ensure_ascii=True)
    return sha256(text.encode('utf-8')).hexdigest()


def digest(character='a'):
    return character * 64


def declaration(**changes):
    values = dict(
        declaration_id=DeclarationId('/m.crk', 'declaration', 'fn', 'f'), occurrence=0, ambiguous=False,
        signature_sha256=digest('1'), body_sha256=digest('2'), diagnostic_revision_sha256=digest('3'),
        spelling_sha256=digest('4'), start=0, end=1, line=1, column=1)
    values.update(changes)
    return DeclarationIdentity(**values)


class StableBytesTests(unittest.TestCase):
    def build(self, source=SOURCE, path=PATH):
        return build_module_identity(path, source, _parse_module(path, source))

    def rows(self, identity):
        # Path-independent fields only: the pins hold on every host.
        return tuple((d.declaration_id.kind, d.declaration_id.name, d.occurrence, d.ambiguous,
                      d.signature_sha256, d.body_sha256, d.spelling_sha256,
                      d.start, d.end, d.line, d.column)
                     for d in identity.declarations)

    def test_fixture_digests_match_the_pinned_revision(self):
        identity = self.build()
        self.assertEqual((identity.source_sha256, identity.signature_sha256, identity.body_sha256), MODULE)
        self.assertEqual(self.rows(identity), DECLARATIONS)
        self.assertEqual(identity.format, FORMAT)
        self.assertEqual(identity.module_path, str(PATH.resolve()))
        for found in identity.declarations:
            name = found.declaration_id.name
            self.assertEqual(found.declaration_id.module_path, str(PATH.resolve()), name)
            self.assertEqual(found.diagnostic_revision_sha256, reference_hash(
                [str(PATH), identity.source_sha256, found.start, found.end, found.line, found.column]), name)
            self.assertEqual(found.source_location_sha256, reference_hash(
                [str(PATH.resolve()), found.start, found.end, found.line, found.column,
                 found.spelling_sha256]), name)
            self.assertEqual(found.spelling_sha256,
                             sha256(SOURCE[found.start:found.end].encode('utf-8')).hexdigest(), name)
        for part in ('signature', 'body'):
            self.assertEqual(getattr(identity, part + '_sha256'), reference_hash([FORMAT, part, [
                [d.declaration_id.namespace, d.declaration_id.kind, d.declaration_id.name, d.occurrence,
                 getattr(d, part + '_sha256')] for d in identity.declarations]]), part)

    def test_hash_is_compact_ascii_json_under_sha256(self):
        self.assertEqual(tuple(semantic_identity._hash(value) for value in HASH_INPUTS), HASHES)
        for value in HASH_INPUTS:
            self.assertEqual(semantic_identity._hash(value), reference_hash(value))
        # A tuple and a list of the same items are one identity.
        self.assertEqual(semantic_identity._hash((1, ('a', 'b'))), semantic_identity._hash([1, ['a', 'b']]))

    def test_declaration_hashes_follow_the_token_contract(self):
        source = 'pub fn area(w: i32, h: i32) -> i32 { return w * h }\n'
        found, = self.build(source).declarations
        from crank_lang.frontend.frontend import lex
        lexed = [[t.kind, t.text] for t in lex(source)[0] if t.kind not in {'space', 'comment', 'nl', 'eof'}]
        self.assertEqual([text for _, text in lexed[:4]], ['pub', 'fn', 'area', '('])
        split = [text for _, text in lexed].index('{')
        self.assertEqual(found.signature_sha256,
                         reference_hash([FORMAT, 'fn', 'signature', lexed[:split]]))
        self.assertEqual(found.body_sha256, reference_hash([FORMAT, 'fn', 'body', lexed[split:]]))
        end = len(source) - 1
        self.assertEqual(found.diagnostic_revision_sha256, reference_hash(
            [str(PATH), sha256(source.encode('utf-8')).hexdigest(), 0, end, 1, 1]))
        self.assertEqual(found.spelling_sha256, sha256(source[:end].encode('utf-8')).hexdigest())
        self.assertEqual(found.source_location_sha256, reference_hash(
            [str(PATH.resolve()), 0, end, 1, 1, found.spelling_sha256]))
        identity = self.build(source)
        self.assertEqual(identity.signature_sha256, reference_hash(
            [FORMAT, 'signature', [['declaration', 'fn', 'area', 0, found.signature_sha256]]]))
        self.assertEqual(identity.body_sha256, reference_hash(
            [FORMAT, 'body', [['declaration', 'fn', 'area', 0, found.body_sha256]]]))

    def test_edits_invalidate_exactly_the_revisions_they_touch(self):
        base = {d.declaration_id.name: d for d in self.build().declarations if d.declaration_id.name != 'same'}
        body = {d.declaration_id.name: d for d in self.build(SOURCE.replace('n + n', 'n * 2')).declarations
                if d.declaration_id.name != 'same'}
        for name, before in base.items():
            after = body[name]
            self.assertEqual(before.signature_sha256, after.signature_sha256, name)
            self.assertEqual(before.body_sha256 == after.body_sha256, name != 'twice', name)
            # Same length edit: later declarations keep their coordinates and spelling.
            self.assertEqual(before.source_location_sha256 == after.source_location_sha256,
                             name != 'twice', name)
            # The diagnostic revision covers the whole source revision.
            self.assertNotEqual(before.diagnostic_revision_sha256, after.diagnostic_revision_sha256, name)
        signature = {d.declaration_id.name: d for d in
                     self.build(SOURCE.replace('twice(n: i32)', 'twice(n: i64)')).declarations
                     if d.declaration_id.name != 'same'}
        for name, before in base.items():
            after = signature[name]
            self.assertEqual(before.signature_sha256 == after.signature_sha256, name != 'twice', name)
            self.assertEqual(before.body_sha256, after.body_sha256, name)
        moved = {d.declaration_id.name: d for d in self.build('\n' + SOURCE).declarations
                 if d.declaration_id.name != 'same'}
        for name, before in base.items():
            after = moved[name]
            self.assertEqual((before.signature_sha256, before.body_sha256, before.spelling_sha256),
                             (after.signature_sha256, after.body_sha256, after.spelling_sha256), name)
            self.assertNotEqual(before.source_location_sha256, after.source_location_sha256, name)
        # Trivia is not part of a signature or body, but is part of the spelling.
        spaced = {d.declaration_id.name: d for d in
                  self.build(SOURCE.replace('return p.x * p.y', 'return p.x  *  p.y')).declarations}
        self.assertEqual(base['area'].body_sha256, spaced['area'].body_sha256)
        self.assertNotEqual(base['area'].spelling_sha256, spaced['area'].spelling_sha256)

    def test_repeated_builds_are_equal_and_share_no_state(self):
        first = self.build()
        with self.assertRaises(TypeError):
            semantic_identity._hash(object())
        cycle = []
        cycle.append(cycle)
        with self.assertRaisesRegex(ValueError, 'Circular reference'):
            semantic_identity._hash(cycle)
        other = self.build('fn other() -> i32 { return 3 }\n')
        self.assertEqual(self.build(), first)
        self.assertEqual(self.rows(self.build()), self.rows(first))
        self.assertNotEqual(other.signature_sha256, first.signature_sha256)


class ValidationTests(unittest.TestCase):
    def test_digest_accepts_only_sixty_four_hexadecimal_characters(self):
        for accepted in ('0123456789abcdef' * 4, '0123456789ABCDEF' * 4, 'aB' * 32):
            semantic_identity._digest(accepted)
            declaration(signature_sha256=accepted)

        class Text(str):
            pass

        rejected = (
            'a' * 63, 'a' * 65, '', 'g' + 'a' * 63, 'a' * 63 + 'g', 'a' * 31 + 'g' + 'a' * 32,
            ' ' + 'a' * 63, 'a' * 63 + ' ', 'a' * 63 + '\n', 'a' * 31 + ' ' + 'a' * 32,
            'a' * 63 + '\u0663', 'a' * 63 + '\uff11', '0x' + 'a' * 62, '-' + 'a' * 63,
            b'a' * 64, Text('a' * 64), None, 64, ['a'] * 64, tuple('a' * 64))
        for value in rejected:
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, '64-character hexadecimal'):
                    semantic_identity._digest(value)
        for field in ('signature_sha256', 'body_sha256', 'diagnostic_revision_sha256', 'spelling_sha256'):
            for value in ('a' * 63 + 'g', 'a' * 63, None):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(ValueError, '64-character hexadecimal'):
                        declaration(**{field: value})
        for field in ('source_sha256', 'signature_sha256', 'body_sha256'):
            values = dict(module_path='/m.crk', source_sha256=digest(), declarations=(),
                          signature_sha256=digest(), body_sha256=digest())
            values[field] = 'z' * 64
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, '64-character hexadecimal'):
                    ModuleIdentity(**values)

    def test_records_reject_values_that_are_not_plain(self):
        class Text(str):
            pass

        for position in range(4):
            for bad in (Text('x'), b'x', None, 1):
                fields = ['/m.crk', 'declaration', 'fn', 'f']
                fields[position] = bad
                with self.subTest(position=position, bad=bad):
                    with self.assertRaisesRegex(ValueError, 'plain immutable strings'):
                        DeclarationId(*fields)
        for field in ('occurrence', 'start', 'end', 'line', 'column'):
            for bad in (True, 1.0, '1', None):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaisesRegex(ValueError, 'valid integer positions'):
                        declaration(**{field: bad})
        for changes in ({'occurrence': -1}, {'start': -1}, {'start': 2, 'end': 1}, {'line': 0}, {'column': 0}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, 'valid integer positions'):
                    declaration(**changes)
        for changes in ({'declaration_id': ('/m.crk', 'declaration', 'fn', 'f')}, {'ambiguous': 0}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, 'frozen ID and boolean ambiguity'):
                    declaration(**changes)
        # A mistyped position is reported before any comparison can raise TypeError.
        with self.assertRaisesRegex(ValueError, 'valid integer positions'):
            declaration(occurrence=0, start='0', end=None)
        self.assertEqual(declaration(start=3, end=3).end, 3)

    def test_function_instance_id_requires_four_plain_strings(self):
        source_id = ('/m.crk', 'declaration', 'fn', 'f')
        parameters = (('T', True), ('n', False), ('N', True))
        mapping = {'T': Ty('i32'), 'N': 4}
        self.assertEqual(function_instance_id(source_id, parameters, mapping),
                         (source_id, (('T', ('type', 'i32', None, None, ())), ('N', ('int', 4)))))
        self.assertEqual(function_instance_id(source_id, (), {}), (source_id, ()))

        class Text(str):
            pass

        for bad in (list(source_id), source_id[:3], source_id + ('x',), None,
                    ('/m.crk', 'declaration', 'fn', Text('f')), ('/m.crk', 'declaration', 'fn', None),
                    (b'/m.crk', 'declaration', 'fn', 'f')):
            with self.subTest(bad=bad):
                self.assertIsNone(function_instance_id(bad, parameters, mapping))
        self.assertIsNone(function_instance_id(source_id, parameters, {'T': Ty('i32')}))
        self.assertIsNone(function_instance_id(source_id, (('T', 1),), mapping))


if __name__ == '__main__':
    unittest.main()
