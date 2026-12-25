"""crank sbom: SPDX 2.3 and CycloneDX 1.5 documents from crank.lock and the unsafe report."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.lockfile import compiler_identity, lock_command, read_lock, bytes_digest
from crank_lang.tooling.sbom import NOT_LOCKED, sbom_command, sbom_text

def sha1(text): return hashlib.sha1(text.encode()).hexdigest()


MAIN = 'import "lib:lib"\nfn main() { lib.act() }\n'
LIB = ('extern "C" fn c_work() -> i32;\n'
       'pub fn act() {}\n'
       'pub fn never_called() {\n'
       'unsafe { c_work() }\n'
       '}\n')


class SbomTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / 'lib').mkdir()
        (self.root / 'app').mkdir()
        # The expected checksums below describe exactly these UTF-8 bytes.
        (self.root / 'lib/lib.crk').write_bytes(LIB.encode('utf-8'))
        self.entry = self.root / 'app/main.crk'
        self.entry.write_bytes(MAIN.encode('utf-8'))
        (self.root / 'app/crank.toml').write_text('[package]\nname = "demo"\nallow-unsafe = ["lib"]\n[collections]\nlib = "../lib"\n')

    def lock(self):
        self.assertEqual(lock_command(self.root / 'app', out=lambda line: None), 0)
        return read_lock(self.root / 'app/crank.lock')

    def test_root_without_path_uses_configured_location_and_verifies_bytes(self):
        from unittest.mock import patch
        with patch("crank_lang.frontend.lockfile.relative_root", return_value=None):
            self.lock()
        with patch("os.path.relpath", side_effect=ValueError("different volume")):
            text = sbom_text(self.entry)
        self.assertIn("lib:lib.crk", text)
        self.assertNotIn(str(self.root), text)
        self.assertNotIn("at None", text)
        (self.root / "lib/lib.crk").write_text(LIB + "// changed\n")
        from crank_lang.frontend.lockfile import LockError
        with self.assertRaises(LockError):
            sbom_text(self.entry)

    def test_moved_root_uses_current_location_and_avoids_project_duplicates(self):
        self.lock()
        original = (self.root / "app/crank.lock").read_bytes()
        (self.root / "lib").rename(self.root / "app/moved")
        config = self.root / "app/crank.toml"
        config.write_text(config.read_text().replace("../lib", "moved"))
        spdx = json.loads(sbom_text(self.entry))
        self.assertEqual([f["fileName"] for f in spdx["files"]], ["./project/main.crk", "./lib/lib.crk"])
        lib = next(p for p in spdx["packages"] if p["name"] == "lib")
        self.assertEqual(lib["sourceInfo"], "named root lib at moved")
        cyclone = json.loads(sbom_text(self.entry, "cyclonedx"))
        self.assertEqual([f["name"] for f in cyclone["metadata"]["component"]["components"]], ["main.crk"])
        self.assertEqual(cyclone["components"][1]["properties"], [{"name": "crank:root:path", "value": "moved"}])
        self.assertEqual((self.root / "app/crank.lock").read_bytes(), original)

    def test_moved_root_checks_even_unused_files_in_the_active_copy(self):
        from shutil import copytree
        unused = self.root / "lib/unused.crk"
        unused.write_bytes((self.root / "lib/lib.crk").read_bytes())
        self.lock()
        copytree(self.root / "lib", self.root / "replacement")
        (self.root / "replacement/unused.crk").write_bytes(b"")
        config = self.root / "app/crank.toml"
        config.write_text(config.read_text().replace("../lib", "../replacement"))
        for fmt in ("spdx", "cyclonedx"):
            with self.subTest(fmt=fmt), self.assertRaisesRegex(ValueError, "lib:unused.crk differs from crank.lock"):
                sbom_text(self.entry, fmt)

    def test_tree_digest_must_match_the_locked_files(self):
        roots = self.lock()
        lock = self.root / "app/crank.lock"
        original = lock.read_text()
        tree = roots["lib"]["tree"]
        lock.write_text(original.replace(tree, "sha256:" + "0" * 64))
        for fmt in ("spdx", "cyclonedx"):
            with self.subTest(fmt=fmt), self.assertRaisesRegex(ValueError, "root lib tree"):
                sbom_text(self.entry, fmt)

    def test_omitted_tree_digest_is_derived_from_verified_files(self):
        tree = self.lock()["lib"]["tree"]
        lock = self.root / "app/crank.lock"
        lock.write_text(lock.read_text().replace(f'tree = "{tree}"\n', ""))
        self.assertIsNone(read_lock(lock)["lib"]["tree"])
        spdx = json.loads(sbom_text(self.entry))
        lib = next(p for p in spdx["packages"] if p["name"] == "lib")
        self.assertEqual(lib["checksums"][0]["checksumValue"], tree.removeprefix("sha256:"))
        cyclone = json.loads(sbom_text(self.entry, "cyclonedx"))
        self.assertEqual(cyclone["components"][1]["hashes"][0]["content"], tree.removeprefix("sha256:"))
        self.assertIsNone(read_lock(lock)["lib"]["tree"])

    def test_stale_path_is_dropped_when_the_root_moves_across_volumes(self):
        from unittest.mock import patch
        self.assertEqual(self.lock()["lib"]["path"], "../lib")
        with patch("os.path.relpath", side_effect=ValueError("different volume")):
            for fmt in ("spdx", "cyclonedx"):
                with self.subTest(fmt=fmt):
                    text = sbom_text(self.entry, fmt)
                    self.assertNotIn("../lib", text)
                    self.assertIn("lib:lib.crk", text)

    def test_spdx_lists_roots_files_compiler_and_places(self):
        lock = self.lock()
        text = sbom_text(self.root / 'app')
        self.assertEqual(text, sbom_text(self.entry))
        document = json.loads(text)
        self.assertEqual((document['spdxVersion'], document['name']), ('SPDX-2.3', 'demo'))
        self.assertNotIn(str(self.root), text)
        packages = {package['name']: package for package in document['packages']}
        self.assertEqual(set(packages), {'demo', 'crank', 'lib'})
        self.assertEqual(packages['lib']['checksums'], [{'algorithm': 'SHA256', 'checksumValue': lock['lib']['tree'].removeprefix('sha256:')}])
        self.assertEqual(packages['crank']['checksums'][0]['checksumValue'], compiler_identity().removeprefix('crank sha256:'))
        self.assertEqual(document['creationInfo']['comment'], compiler_identity())
        self.assertEqual(document['files'], [
            {'SPDXID': 'SPDXRef-File-project-main.crk', 'fileName': './project/main.crk', 'comment': NOT_LOCKED,
             'checksums': [{'algorithm': 'SHA1', 'checksumValue': sha1(MAIN)},
                           {'algorithm': 'SHA256', 'checksumValue': bytes_digest(MAIN.encode('utf-8')).removeprefix('sha256:')}]},
            {'SPDXID': 'SPDXRef-File-lib-lib.crk', 'fileName': './lib/lib.crk',
             'checksums': [{'algorithm': 'SHA1', 'checksumValue': sha1(LIB)},
                           {'algorithm': 'SHA256', 'checksumValue': bytes_digest(LIB.encode('utf-8')).removeprefix('sha256:')}]}])
        self.assertEqual(packages['demo']['packageVerificationCode'], {'packageVerificationCodeValue': sha1(sha1(MAIN))})
        self.assertTrue(packages['lib']['filesAnalyzed'])
        self.assertEqual(packages['lib']['packageVerificationCode'], {'packageVerificationCodeValue': sha1(sha1(LIB))})
        self.assertIn({'spdxElementId': 'SPDXRef-Root-lib', 'relationshipType': 'CONTAINS', 'relatedSpdxElement': 'SPDXRef-File-lib-lib.crk'},
                      document['relationships'])
        self.assertEqual([note['comment'] for note in document['annotations']],
                         ['crank:unsafe extern c_work at ../lib/lib.crk:1 in lib; allowed; permission: none',
                          'crank:unsafe unsafe at ../lib/lib.crk:4 in lib; allowed; permission: none'])

    def test_cyclonedx_lists_the_same(self):
        lock = self.lock()
        document = json.loads(sbom_text(self.root / 'app', 'cyclonedx'))
        self.assertEqual((document['bomFormat'], document['specVersion']), ('CycloneDX', '1.5'))
        self.assertEqual(document['metadata']['component']['name'], 'demo')
        self.assertEqual(document['metadata']['component']['components'], [
            {'type': 'file', 'bom-ref': 'project:main.crk', 'name': 'main.crk', 'properties': [{'name': 'crank:locked', 'value': 'false'}],
             'hashes': [{'alg': 'SHA-1', 'content': sha1(MAIN)}, {'alg': 'SHA-256', 'content': bytes_digest(MAIN.encode('utf-8')).removeprefix('sha256:')}]}])
        self.assertEqual(document['metadata']['properties'], [{'name': 'crank:compiler', 'value': compiler_identity()}])
        compiler, lib = document['components']
        self.assertEqual((compiler['name'], compiler['components']), ('crank', []))
        self.assertEqual((lib['name'], lib['hashes'][0]['content']), ('lib', lock['lib']['tree'].removeprefix('sha256:')))
        self.assertEqual([(file['name'], file['hashes']) for file in lib['components']],
                         [('lib.crk', [{'alg': 'SHA-1', 'content': sha1(LIB)}, {'alg': 'SHA-256', 'content': bytes_digest(LIB.encode('utf-8')).removeprefix('sha256:')}])])
        self.assertEqual([p['name'] for p in document['properties']], ['crank:unsafe', 'crank:unsafe'])
        self.assertEqual(document['dependencies'], [{'ref': 'package:demo', 'dependsOn': ['root:lib']}])

    def test_spdx_preserves_distinct_paths_and_root_names_after_normalization(self):
        for name in ("extra_lib", "extra__lib"):
            folder = self.root / name
            (folder / "a").mkdir(parents=True)
            for path in ("a/b.crk", "a_b.crk", "a-b.crk"):
                (folder / path).write_bytes(b"")
            with (self.root / "app/crank.toml").open("a") as config:
                config.write(f'{name} = "../{name}"\n')
        self.lock()
        text = sbom_text(self.entry)
        self.assertEqual(text, sbom_text(self.entry))
        doc = json.loads(text)
        ids = [row["SPDXID"] for row in doc["packages"] + doc["files"]]
        self.assertEqual(len(ids), len(set(ids)))
        packages = {p["SPDXID"]: p["name"] for p in doc["packages"]}
        files = {f["SPDXID"]: f["fileName"] for f in doc["files"]}
        contains = [r for r in doc["relationships"] if r["relationshipType"] == "CONTAINS"]
        for name in ("extra_lib", "extra__lib"):
            paths = [files[r["relatedSpdxElement"]] for r in contains if packages[r["spdxElementId"]] == name]
            self.assertCountEqual(paths, [f"./{name}/{p}" for p in ("a/b.crk", "a_b.crk", "a-b.crk")])

    def test_document_identity_includes_linked_inputs_and_dependency_metadata(self):
        self.lock()
        lock = self.root / "app/crank.lock"
        original = lock.read_bytes()
        for fmt, key in (("spdx", "documentNamespace"), ("cyclonedx", "serialNumber")):
            with self.subTest(format=fmt):
                lock.write_bytes(original)
                plain = json.loads(sbom_text(self.entry, fmt))[key]
                linked = json.loads(sbom_text(self.entry, fmt, linked=[("--foreign-object", "work.o")]))[key]
                self.assertNotEqual(plain, linked)
                lock.write_bytes(original.replace(b'path = "../lib"', b'path = "../lib"\norigin = "file:lib"'))
                self.assertNotEqual(plain, json.loads(sbom_text(self.entry, fmt))[key])

    def test_relocated_checkout_keeps_the_same_document_and_identity(self):
        from shutil import copytree
        self.lock()
        with tempfile.TemporaryDirectory() as folder:
            checkout = copytree(self.root, Path(folder) / "another checkout")
            for fmt in ("spdx", "cyclonedx"):
                with self.subTest(format=fmt):
                    self.assertEqual(sbom_text(self.entry, fmt), sbom_text(checkout / "app/main.crk", fmt))

    def test_output_is_the_same_bytes_each_time(self):
        self.lock()
        for format in ('spdx', 'cyclonedx'):
            self.assertEqual(sbom_text(self.root / 'app', format), sbom_text(self.root / 'app', format))

    def test_a_file_that_left_the_lock_is_refused(self):
        self.lock()
        (self.root / 'lib/unused.crk').write_text('pub fn idle() {}\n')
        self.lock()
        (self.root / 'lib/unused.crk').write_text('pub fn idle() { print(1) }\n')
        with self.assertRaisesRegex(ValueError, 'lib:unused.crk differs from crank.lock'): sbom_text(self.root / 'app')

    def test_digests_are_of_the_bytes_on_disk(self):
        crlf = LIB.replace('\n', '\r\n').encode()
        marked = b'\xef\xbb\xbfpub fn idle() {}\r\n'
        project = MAIN.replace('\n', '\r\n').encode()
        self.entry.write_bytes(project)
        (self.root / 'lib/lib.crk').write_bytes(crlf)
        (self.root / 'lib/marked.crk').write_bytes(marked)
        lock = self.lock()
        self.assertEqual(lock['lib']['files'], {'lib.crk': 'sha256:' + hashlib.sha256(crlf).hexdigest(),
                                                'marked.crk': 'sha256:' + hashlib.sha256(marked).hexdigest()})
        # The build reads lib.crk with its line ends translated and still agrees with the lock.
        files = {file['fileName']: {c['algorithm']: c['checksumValue'] for c in file['checksums']}
                 for file in json.loads(sbom_text(self.root / 'app'))['files']}
        self.assertEqual(files['./lib/lib.crk'], {'SHA1': hashlib.sha1(crlf).hexdigest(), 'SHA256': hashlib.sha256(crlf).hexdigest()})
        self.assertEqual(files['./lib/marked.crk'], {'SHA1': hashlib.sha1(marked).hexdigest(), 'SHA256': hashlib.sha256(marked).hexdigest()})

        self.assertEqual(files['./project/main.crk'], {'SHA1': hashlib.sha1(project).hexdigest(),
                                                        'SHA256': hashlib.sha256(project).hexdigest()})
        cyclone = json.loads(sbom_text(self.entry, 'cyclonedx'))
        own, = cyclone['metadata']['component']['components']
        lib_file, marked_file = cyclone['components'][1]['components']
        for item, raw in ((own, project), (lib_file, crlf), (marked_file, marked)):
            self.assertEqual(item['hashes'], [{'alg': 'SHA-1', 'content': hashlib.sha1(raw).hexdigest()},
                                              {'alg': 'SHA-256', 'content': hashlib.sha256(raw).hexdigest()}])

        # A newline-only edit keeps the decoded source but invalidates the lock.
        (self.root / 'lib/lib.crk').write_bytes(LIB.encode('utf-8'))
        for fmt in ('spdx', 'cyclonedx'):
            with self.subTest(fmt=fmt), self.assertRaisesRegex(ValueError, 'lib:lib.crk differs from crank.lock'):
                sbom_text(self.entry, fmt)

    def test_bundled_files_the_program_reads_belong_to_the_compiler(self):
        from crank_lang.frontend.modules import BUNDLED_CORE
        self.entry.write_text('import "core:option"\n' + MAIN)
        self.lock()
        data = (BUNDLED_CORE / 'option.crk').read_bytes()
        document = json.loads(sbom_text(self.root / 'app'))
        files = {file['fileName']: file for file in document['files']}
        self.assertEqual(files['./core/option.crk']['checksums'], [{'algorithm': 'SHA1', 'checksumValue': hashlib.sha1(data).hexdigest()},
                                                                   {'algorithm': 'SHA256', 'checksumValue': hashlib.sha256(data).hexdigest()}])
        compiler = next(package for package in document['packages'] if package['name'] == 'crank')
        bundled = sorted(c['checksumValue'] for name, file in files.items() if name.startswith(('./core/', './base/'))
                         for c in file['checksums'] if c['algorithm'] == 'SHA1')
        self.assertTrue(compiler['filesAnalyzed'])
        self.assertEqual(compiler['packageVerificationCode'], {'packageVerificationCodeValue': sha1(''.join(bundled))})
        self.assertIn({'spdxElementId': 'SPDXRef-Compiler', 'relationshipType': 'CONTAINS', 'relatedSpdxElement': files['./core/option.crk']['SPDXID']},
                      document['relationships'])
        names = [file['name'] for file in json.loads(sbom_text(self.root / 'app', 'cyclonedx'))['components'][0]['components']]
        self.assertIn('core/option.crk', names)

    def test_a_root_inside_the_project_is_listed_once_under_its_name(self):
        inner = 'pub fn act() {}\n'
        (self.root / 'app/vendor/inner').mkdir(parents=True)
        (self.root / 'app/vendor/inner/inner.crk').write_bytes(inner.encode('utf-8'))
        (self.root / 'app/crank.toml').write_text('[package]\nname = "demo"\n[collections]\ninner = "vendor/inner"\n')
        main = 'import "inner:inner"\nfn main() { inner.act() }\n'
        self.entry.write_bytes(main.encode('utf-8'))
        lock = self.lock()
        self.assertEqual(lock['inner']['files'], {'inner.crk': bytes_digest(inner.encode('utf-8'))})
        document = json.loads(sbom_text(self.root / 'app'))
        self.assertEqual([file['fileName'] for file in document['files']], ['./project/main.crk', './inner/inner.crk'])
        packages = {package['name']: package for package in document['packages']}
        self.assertEqual(packages['demo']['packageVerificationCode'], {'packageVerificationCodeValue': sha1(sha1(main))})
        self.assertEqual(packages['inner']['packageVerificationCode'], {'packageVerificationCodeValue': sha1(sha1(inner))})
        cyclone = json.loads(sbom_text(self.root / 'app', 'cyclonedx'))
        self.assertEqual([file['name'] for file in cyclone['metadata']['component']['components']], ['main.crk'])

    def test_linked_inputs_are_places(self):
        self.lock()
        linked = [('--foreign-object', 'work.o'), ('--link-library', 'c')]
        notes = [note['comment'] for note in json.loads(sbom_text(self.root / 'app', linked=linked))['annotations']]
        self.assertIn('crank:unsafe --foreign-object work.o in project; allowed; permission: none', notes)
        values = [p['value'] for p in json.loads(sbom_text(self.root / 'app', 'cyclonedx', linked=linked))['properties']]
        self.assertIn('--link-library c in project; allowed; permission: none', values)

    def test_malformed_lock_fields_are_refused_in_both_formats(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        self.lock()
        lock = self.root / 'app/crank.lock'
        original = lock.read_text()
        tree = next(line for line in original.splitlines() if line.startswith("tree = "))
        cases = (
            (original.replace('path = "../lib"', 'path = 42'), 'root lib path must be a string'),
            (original.replace(tree, 'tree = true'), 'root lib tree must be a string'),
            (original.replace('path = "../lib"', 'path = "../lib"\norigin = 2026-12-18'),
             'root lib origin must be a string'),
        )
        for malformed, message in cases:
            lock.write_bytes(malformed.encode('utf-8'))
            for format in ('spdx', 'cyclonedx'):
                with self.subTest(message=message, format=format):
                    out, error = StringIO(), StringIO()
                    with redirect_stdout(out), redirect_stderr(error):
                        status = sbom_command(self.root / 'app', format)
                    self.assertEqual(status, 2)
                    self.assertEqual(out.getvalue(), '')
                    self.assertIn(message, error.getvalue())
                    self.assertEqual(lock.read_text(), malformed)

    def test_faults_of_the_project_file_are_refused(self):
        self.lock()
        config = self.root / 'app/crank.toml'
        good = config.read_text(encoding='utf-8')
        for added, code in (('[permissions]\nlib = 1\n', 'E414'), ('[package.more]\n', 'E800')):
            with self.subTest(code):
                config.write_text(good + added, encoding='utf-8')
                with self.assertRaisesRegex(ValueError, code): sbom_text(self.root / 'app')

    def test_a_project_without_a_lock_is_refused(self):
        self.assertEqual(sbom_command(self.root / 'app'), 2)


if __name__ == '__main__':
    unittest.main()
