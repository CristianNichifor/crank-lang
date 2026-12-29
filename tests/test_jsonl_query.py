"""Exercise the native JSON Lines query command with real stdin and files."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications/jsonl_query/main.crk"
PROGRAM = "program.exe" if sys.platform == "win32" else "program"


class ProjectionMemoryTests(unittest.TestCase):
    def test_short_rows_need_no_maximum_projection_allocation(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "crank"), "run", "--memory-limit", "256KiB",
             str(APP), "--", "--project", "/k", "x", "-", *(["/v"] * 16)],
            input=b'{"k":"x","v":7}\n', cwd=ROOT, capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"[" + b",".join([b"7"] * 16) + b"]\n")
        self.assertIn(b"lines=1 matched=1 emitted=1 errors=0", result.stderr)


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class JsonlQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        built = subprocess.run(
            [sys.executable, str(ROOT / "crank"), "build", str(APP), "--target",
             "native", "-o", str(cls.folder / "native")],
            cwd=ROOT, capture_output=True, text=True, timeout=300,
        )
        if built.returncode != 0:
            raise RuntimeError(built.stdout + built.stderr)
        cls.program = cls.folder / "native" / PROGRAM

    def invoke(self, *args, data=b""):
        return subprocess.run(
            [str(self.program), *args], cwd=self.folder, input=data,
            capture_output=True, timeout=30,
        )

    def test_stdin_mixed_json_values_and_counts(self):
        result = self.invoke("kind", "ok", "id", data=(
            b'{"kind":"o\\u006b","id":[1, false]}\r\n'
            b'{"kind":"skip","id":3}\n'
            b'{"kind":"ok"}\n'
            b'{"kind":"ok","i\\u0064":null}'
        ))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"[1, false]\nnull\n")
        self.assertEqual(result.stderr, b"lines=4 matched=3 emitted=2 errors=0\n")

    def test_limit_counts_complete_rows_and_stops_before_later_errors(self):
        wire = (b'{"k":"skip","v":1}\n{"k":"x"}\n{"k":"x","v":null}\n'
                b'{"k":"x","v":1.20e+03}\ninvalid\n')
        path = self.folder / "bounded query.jsonl"
        path.write_bytes(wire)
        for args in (("k", "x", "v"), ("--pointer", "/k", "x", "/v", "-"),
                     ("--scalar", "/k", r'"\u0078"', "/v", path),
                     ("--project", "/k", "x", "-", *(["/v"] * 16))):
            with self.subTest(args=args):
                result = self.invoke("--limit", "02", *args, data=b"ignored" if path in args else wire)
                rows = [b"null", b"1.20e+03"]
                if args[0] == "--project":
                    rows = [b"[" + b",".join([value] * 16) + b"]" for value in rows]
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (0, b"\n".join(rows) + b"\n", b"lines=4 matched=3 emitted=2 errors=0\n"))

    def test_limit_preserves_earlier_errors_and_normal_eof(self):
        result = self.invoke("--limit", "1", "k", "x", "v", data=b'?\n{"k":"x","v":7}\n?\n')
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, b"7\n", b"jsonl_query: line 1: invalid JSON syntax\n"
                                     b"lines=2 matched=1 emitted=1 errors=1\n"))
        result = self.invoke("--limit", "2", "k", "x", "v", data=b'{"k":"x","v":7}')
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, b"7\n", b"lines=1 matched=1 emitted=1 errors=0\n"))

    def test_limit_validation_precedes_file_open_and_keeps_literal_field(self):
        self.assertIn(b"--limit N", self.invoke("--help").stdout)
        for value in ("", "0", "00", "-1", "+1", "1.5", " 1", "1 ", "18446744073709551616"):
            with self.subTest(value=value):
                result = self.invoke("--limit", value, "k", "x", "v", "missing.jsonl")
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn(b"usage: jsonl_query", result.stderr)
        result = self.invoke("--limit", "x", "v", data=b'{"--limit":"x","v":7}')
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, b"7\n", b"lines=1 matched=1 emitted=1 errors=0\n"))

    def test_skip_pages_complete_rows_in_all_modes(self):
        wire = (b'{"k":"y","v":1}\n{"k":"x"}\n?\n{"k":"x","v":null}\n'
                b'{"k":"x","v":1.20e+03}\ninvalid\n')
        path = self.folder / "paged query.jsonl"
        path.write_bytes(wire)
        for args in (("k", "x", "v"), ("--pointer", "/k", "x", "/v", "-"),
                     ("--scalar", "/k", r'"\u0078"', "/v", path),
                     ("--project", "/k", "x", "-", *(["/v"] * 16))):
            with self.subTest(args=args):
                result = self.invoke("--skip", "01", "--limit", "1", *args,
                                     data=b"ignored" if path in args else wire)
                row = b"1.20e+03"
                if args[0] == "--project":
                    row = b"[" + b",".join([row] * 16) + b"]"
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (1, row + b"\n", b"jsonl_query: line 3: invalid JSON syntax\n"
                                                  b"lines=5 matched=3 emitted=1 errors=1\n"))

    def test_skip_without_limit_and_beyond_eof(self):
        wire = b'{"k":"x","v":1}\n{"k":"x","v":2}'
        for skip, output in (("0", b"1\n2\n"), ("1", b"2\n"), ("18446744073709551615", b"")):
            with self.subTest(skip=skip):
                result = self.invoke("--skip", skip, "k", "x", "v", data=wire)
                self.assertEqual((result.returncode, result.stdout), (0, output))
                self.assertEqual(result.stderr, b"lines=2 matched=2 emitted=%d errors=0\n"
                                 % len(output.splitlines()))

    def test_skip_validation_precedes_file_open(self):
        self.assertIn(b"--skip N", self.invoke("--help").stdout)
        for value in ("", "-1", "+1", "1.5", " 1", "1 ", "18446744073709551616"):
            with self.subTest(value=value):
                result = self.invoke("--skip", value, "k", "x", "v", "missing.jsonl")
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn(b"usage: jsonl_query", result.stderr)

    def test_stream_across_buffer_refills_matches_decoded_json(self):
        records = [{"kind": "café" if index % 3 else "other",
                    "data": [index, {"message": "a\nb" * (index % 11)}]}
                   for index in range(5000)]
        wire = b"\n".join(json.dumps(row).encode() for row in records)
        self.assertGreater(len(wire), 4 * 65536)
        result = self.invoke("kind", "café", "data", data=wire)
        self.assertEqual(result.returncode, 0, result.stderr)
        want = [row["data"] for row in records if row["kind"] == "café"]
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], want)
        self.assertEqual(result.stderr, f"lines=5000 matched={len(want)} emitted={len(want)} errors=0\n".encode())

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("prlimit"), "needs Linux prlimit")
    def test_ten_times_more_input_under_one_address_space_limit(self):
        # Large records, small outputs. The larger file exceeds the child's address space.
        path = self.folder / "bounded.jsonl"
        record = b'{"kind":"ok","id":7,"pad":"' + b"x" * 32768 + b'"}\n'
        command = ["prlimit", "--as=25165824:25165824", "--", self.program, "kind", "ok", "id", path]
        for rows in (100, 1000):
            with self.subTest(rows=rows):
                with path.open("wb") as stream:
                    for _ in range(rows):
                        stream.write(record)
                result = subprocess.run(command, cwd=self.folder, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"7\n" * rows)
                self.assertEqual(result.stderr, f"lines={rows} matched={rows} emitted={rows} errors=0\n".encode())

    def test_maximum_record_projects_a_complete_line(self):
        prefix = b'{"kind":"ok","id":'
        raw = b'"' + b"x" * (65535 - len(prefix) - 3) + b'"'
        data = prefix + raw + b"}"
        self.assertEqual(len(data), 65535)
        result = self.invoke("kind", "ok", "id", data=data)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, raw + b"\n")

    @unittest.skipUnless(Path("/dev/full").exists(), "requires a failing output device")
    def test_failed_projection_stops_before_later_errors_or_summary(self):
        data = b'bad\n{"kind":"ok","id":7}\nbad\n'
        path = self.folder / "failed projection.jsonl"
        path.write_bytes(data)
        for args in (["kind", "ok", "id"], ["kind", "ok", "id", path],
                     ["--project", "/kind", "ok", "-", "/id", "/id"]):
            with self.subTest(args=args), open("/dev/full", "wb") as full:
                run = subprocess.run([self.program, *args], cwd=self.folder,
                                     input=data, stdout=full, stderr=subprocess.PIPE, timeout=30)
                self.assertEqual(run.returncode, 2)
                self.assertEqual(run.stderr.splitlines(), [
                    b"jsonl_query: line 1: invalid JSON syntax",
                    b"jsonl_query: line 2: output write failed",
                ])

    @unittest.skipUnless(Path("/dev/full").exists(), "requires a failing output device")
    def test_failed_diagnostic_or_summary_is_fatal(self):
        record = b'{"kind":"ok","id":7}\n'
        for data, expected in ((b"bad\n" + record, b""), (record, b"7\n")):
            with self.subTest(data=data), open("/dev/full", "wb") as full:
                run = subprocess.run([self.program, "kind", "ok", "id"], cwd=self.folder,
                                     input=data, stderr=full, stdout=subprocess.PIPE, timeout=30)
                self.assertEqual((run.returncode, run.stdout), (2, expected))

    def test_file_ignores_stdin(self):
        path = self.folder / "input file.jsonl"
        path.write_bytes(b'{"kind":"ok","id":"a\\nvalue"}\n')
        result = self.invoke("kind", "ok", "id", str(path), data=b"invalid stdin")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'"a\\nvalue"\n')
        self.assertEqual(result.stderr, b"lines=1 matched=1 emitted=1 errors=0\n")

    def test_recovers_from_syntax_errors_and_overlong_lines(self):
        valid = b'{"kind":"ok","id":1}'
        maximum = valid + b" " * (65535 - len(valid))
        # Deliberately span multiple reader buffers before the next newline.
        result = self.invoke("kind", "ok", "id", "-", data=(
            maximum + b"\n" + b'{"kind":]}\n' + b"x" * 150000 + b"\n\n"
            + b"[]\n" + valid
        ))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"1\n1\n")
        self.assertEqual(result.stderr.splitlines(), [
            b"jsonl_query: line 2: invalid JSON syntax",
            b"jsonl_query: line 3: record exceeds 65535 bytes",
            b"jsonl_query: line 4: blank line, expected a JSON object",
            b"jsonl_query: line 5: expected a JSON object",
            b"lines=6 matched=2 emitted=2 errors=4",
        ])

    def test_blank_and_non_object_errors_keep_validation_and_error_budget(self):
        wire = b'\t\r\n []\n null\n [1,]\n {"k":"ok","id":9}\n [\xff]\n{"k":"ok","id":4}\n'
        result = self.invoke("--max-errors", "5", "k", "ok", "id", data=wire)
        self.assertEqual((result.returncode, result.stdout), (1, b"9\n"))
        self.assertEqual(result.stderr.splitlines(), [
            b"jsonl_query: line 1: blank line, expected a JSON object",
            b"jsonl_query: line 2: expected a JSON object",
            b"jsonl_query: line 3: expected a JSON object",
            b"jsonl_query: line 4: invalid JSON syntax",
            b"jsonl_query: line 6: invalid UTF-8",
            b"lines=6 matched=1 emitted=1 errors=5",
        ])

    def test_help_usage_and_missing_file(self):
        help_result = self.invoke("--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn(b"usage: jsonl_query", help_result.stdout)
        self.assertEqual(help_result.stderr, b"")

        for arguments in [(), ("a", "b", "c", "-", "extra"), ("a", "b", "c", "")]:
            with self.subTest(arguments=arguments):
                result = self.invoke(*arguments)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"usage: jsonl_query", result.stderr)

        missing = self.invoke("kind", "ok", "id", "missing.jsonl")
        self.assertEqual(missing.returncode, 2)
        self.assertEqual(missing.stdout, b"")
        self.assertIn(b"no such file", missing.stderr)

    def test_pointers_match_python_objects_across_refills(self):
        # Build the request from logical keys. The oracle traverses the Python
        # objects directly without parsing either JSON or pointer syntax.
        def pointer(keys):
            return "".join("/" + key.replace("~", "~0").replace("/", "~1") for key in keys)

        missing = object()

        def resolve(value, keys):
            for key in keys:
                if isinstance(value, dict):
                    value = value.get(key, missing)
                elif isinstance(value, list) and key in map(str, range(len(value))):
                    value = value[int(key)]
                else:
                    return missing
            return value

        filter_keys = ["a/b", "0", "~1", ""]
        output_keys = ["", "café", "1", "x~/y"]
        records = []
        for i in range(1200):
            value = ("ok", "other", None, False, "ok")[i % 5]
            item = {"~1": {"": value}}
            source = ([item], {"0": item}, [], None)[i % 4]
            projected = [None, False, ["a\nb", i], {"k": i}][i // 4 % 4]
            target = {"x~/y": projected} if i % 7 else {}
            records.append({"a/b": source, "": {"café": [i, target]}})
        matched = [row for row in records if resolve(row, filter_keys) == "ok"]
        values = [resolve(row, output_keys) for row in matched]
        emitted = [json.dumps(v).encode() + b"\n" for v in values if v is not missing]
        self.assertTrue(0 < len(emitted) < len(matched) < len(records))
        path = self.folder / "pointer input.jsonl"
        path.write_bytes(b"\r\n".join(json.dumps(row).encode() for row in records))
        self.assertGreater(path.stat().st_size, 65536)
        result = self.invoke("--pointer", pointer(filter_keys), "ok", pointer(output_keys), path,
                             data=b"ignored stdin\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"".join(emitted))
        self.assertEqual(result.stderr, (
            f"lines={len(records)} matched={len(matched)} emitted={len(emitted)} errors=0\n"
        ).encode())

        # Request an array element, a nested key, the containing array and
        # the same key again. A missing key suppresses the entire result.
        columns = [output_keys[:-2] + ["0"], output_keys, output_keys[:-2], output_keys]
        projected = []
        for row in matched:
            items = [resolve(row, keys) for keys in columns]
            if missing not in items:
                projected.append(b"[" + b",".join(json.dumps(item).encode() for item in items) + b"]\n")
        result = self.invoke("--project", pointer(filter_keys), "ok", path,
                             *map(pointer, columns), data=b"ignored stdin\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"".join(projected))
        self.assertEqual(result.stderr, (
            f"lines={len(records)} matched={len(matched)} emitted={len(projected)} errors=0\n"
        ).encode())

    def test_pointer_preserves_first_raw_value_and_recovers_after_errors(self):
        row = br'{"k":{"a":"o\u006b","a":"no"},"x":[{"\u0062":1.20e+03,"b":0}]}'
        wire = b"  " + row + b" \r\n[]\n" + row[:-1] + b',]\n{"k":{"a":"ok"}}'
        result = self.invoke("--pointer", "/k/a", "ok", "/x/0/b", "-", data=wire)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"1.20e+03\n")
        self.assertEqual(result.stderr.splitlines(), [
            b"jsonl_query: line 2: expected a JSON object",
            b"jsonl_query: line 3: invalid JSON syntax",
            b"lines=4 matched=2 emitted=1 errors=2",
        ])
        root = self.invoke("--pointer", "/k/a", "ok", "", "-", data=b"  " + row + b" \r\n")
        self.assertEqual((root.returncode, root.stdout, root.stderr),
                         (0, row + b"\n", b"lines=1 matched=1 emitted=1 errors=0\n"))

    def test_pointer_array_index_spelling_does_not_restrict_object_keys(self):
        for token in ("00", "-", "+0", "1", "18446744073709551616"):
            with self.subTest(token=token):
                wire = b"\n".join(json.dumps({"k": "ok", "x": x}).encode()
                                  for x in (["zero"], {token: "found"}, False))
                result = self.invoke("--pointer", "/k", "ok", "/x/" + token, "-", data=wire)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (0, b'"found"\n', b"lines=3 matched=3 emitted=1 errors=0\n"))

    def test_pointer_usage_before_io_and_literal_field_compatibility(self):
        self.assertIn(b"jsonl_query --pointer FILTER_POINTER STRING_VALUE OUTPUT_POINTER FILE|-",
                      self.invoke("--help").stdout)
        for field, output in (("x", "/y"), ("/x", "y"), ("/~2", "/y"), ("/x", "/missing/~")):
            with self.subTest(field=field, output=output):
                result = self.invoke("--pointer", field, "ok", output, "absent.jsonl")
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn(b"usage: jsonl_query", result.stderr)
        record = b'{"--pointer":"ok","/x":"literal","x":"other"}'
        for file in ([], ["-"]):
            result = self.invoke("--pointer", "ok", "/x", *file, data=record)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, b'"literal"\n', b"lines=1 matched=1 emitted=1 errors=0\n"))

    def test_project_preserves_raw_spelling_and_skips_incomplete_rows(self):
        row = br'{"kind":"o\u006b","x":1.20e+03,"x":2,"a":[false, null]}'
        wire = (b'{"kind":"ok","a":[1,2]}\r\n[]\n' + row[:-1] + b',]\n'
                b'{"kind":"ok","x":0}\n  ' + row + b'  ')
        result = self.invoke("--project", "/kind", "ok", "-", "/x", "", "/a/1", data=wire)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"[1.20e+03," + row + b",null]\n")
        self.assertEqual(result.stderr.splitlines(), [
            b"jsonl_query: line 2: expected a JSON object",
            b"jsonl_query: line 3: invalid JSON syntax",
            b"lines=5 matched=3 emitted=1 errors=2",
        ])

    def test_project_one_and_sixteen_outputs_can_exceed_input_capacity(self):
        # The largest input record fits in one line buffer. The array of
        # duplicate root projections exceeds that buffer even for one root.
        prefix = b'{"kind":"ok","data":"'
        row = prefix + b'x' * (65535 - len(prefix) - 2) + b'"}'
        for count in (1, 16):
            with self.subTest(count=count):
                result = self.invoke("--project", "/kind", "ok", "-", *([""] * count), data=row)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"[" + b",".join([row] * count) + b"]\n")
                self.assertEqual(result.stderr, b"lines=1 matched=1 emitted=1 errors=0\n")

    def test_project_validates_every_pointer_before_io_and_keeps_literal_fields(self):
        self.assertIn(b"jsonl_query --project", self.invoke("--help").stdout)
        for args in (("bad", "ok", "missing.jsonl", "/x"),
                     ("/k", "ok", "missing.jsonl", "/x", "/bad~2"),
                     ("/k", "ok", "missing.jsonl", *(["/x"] * 17)),
                     ("/k", "ok", "", "/x")):
            with self.subTest(args=args):
                result = self.invoke("--project", *args)
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn(b"usage: jsonl_query", result.stderr)
        for file in ([], ["-"]):
            result = self.invoke("--project", "ok", "/x", *file, data=b'{"--project":"ok","/x":1}')
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, b"1\n", b"lines=1 matched=1 emitted=1 errors=0\n"))

    def test_skipped_root_checks_depth_only_after_every_path_resolves(self):
        deep = b"[" * 63 + b"0" + b"]" * 63
        missing = b'{"k":"ok","deep":' + deep + b'}'
        full = b'{"k":"ok","v":' + deep + b'}'
        last = b'{"k":"ok","v":2}'
        wire = b"\n".join([missing, full, b'{"k":"ok","v":1}', last])
        result = self.invoke("--skip", "1", "--project", "/k", "ok", "-", "/k", "", "", "/v", data=wire)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b'["ok",' + last + b',' + last + b',2]\n')
        self.assertEqual(result.stderr.splitlines(), [
            b"jsonl_query: line 2: projected array exceeds the JSON nesting limit",
            b"lines=4 matched=3 emitted=1 errors=1",
        ])

    def test_project_root_respects_container_depth_and_recovers(self):
        def row(levels):
            return b'{"k":"ok","v":' + b"[" * (levels - 1) + b"0" + b"]" * (levels - 1) + b"}"

        wire = b"\n".join([row(64), row(65), row(63)])
        result = self.invoke("--project", "/k", "ok", "-", "/k", "", data=wire)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b'["ok",' + row(63) + b"]\n")
        self.assertEqual(result.stderr.splitlines(), [
            b"jsonl_query: line 1: projected array exceeds the JSON nesting limit",
            b"jsonl_query: line 2: JSON nesting limit exceeded",
            b"lines=3 matched=1 emitted=1 errors=2",
        ])
        result = self.invoke("--project", "/k", "ok", "-", "/v", data=row(64))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"[" * 64 + b"0" + b"]" * 64 + b"\n")

    def test_scalar_queries_against_tagged_json_values(self):
        # Preserve numeric spelling and keep booleans distinct from 0 and 1.
        def number(token):
            return ("number", token)

        def decode(token):
            return json.loads(token, parse_int=number, parse_float=number)

        tokens = ['null', 'true', 'false', '0', '-0', '1', '1.0', '1e0', '1E+0',
                  '"1"', '"true"', '"null"', '""', '"café"', r'"caf\u00e9"',
                  r'"a\u0000b"', r'"\ud83c\udf0d"', '[]', '{}']
        rows = ['{"a/b":[{"~":' + token + '}],"id":' + str(i) + '}' for i, token in enumerate(tokens)]
        rows.extend(['{"a/b":[],"id":100}', '{"a/b":[{}],"id":101}'])
        path = self.folder / "scalar filter.jsonl"
        path.write_bytes("\r\n".join(rows).encode())
        for literal in tokens[:-2]:
            with self.subTest(literal=literal):
                ids = [i for i, token in enumerate(tokens) if decode(token) == decode(literal)]
                result = self.invoke("--scalar", "/a~1b/0/~0", " \t" + literal + "\r\n", "/id", path,
                                     data=b"ignored stdin\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"".join(b"%d\n" % i for i in ids))
                self.assertEqual(result.stderr, (
                    f"lines={len(rows)} matched={len(ids)} emitted={len(ids)} errors=0\n"
                ).encode())

    def test_scalar_null_is_present_and_duplicate_keys_use_first_value(self):
        wire = (b'{"k":null,"k":false,"id":1.20e+03}\n{"k":false,"k":null,"id":1}\n'
                b'null\n{"id":2}\n{"k":null}\n{"k":null,"id":null}')
        result = self.invoke("--scalar", "/k", "null", "/id", "-", data=wire)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"1.20e+03\nnull\n")
        self.assertEqual(result.stderr.splitlines(), [
            b"jsonl_query: line 3: expected a JSON object",
            b"lines=6 matched=3 emitted=2 errors=1",
        ])

    def test_scalar_usage_before_io_and_literal_field_compatibility(self):
        self.assertIn(b"jsonl_query --scalar", self.invoke("--help").stdout)
        bad = ["", " ", "word", "1 2", "+2", "01", "True", "NaN", "[]", "{}", r'"\ud800"', "\vtrue"]
        arguments = [("/k", literal, "/x", "missing.jsonl") for literal in bad]
        arguments.extend([("k", "1", "/x", "missing.jsonl"), ("/k", "1", "/~2", "missing.jsonl"),
                          ("/k", "1", "/x", ""), ("/k", "1", "/x", "-", "/y")])
        for args in arguments:
            with self.subTest(args=args):
                result = self.invoke("--scalar", *args)
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn(b"usage: jsonl_query", result.stderr)
        for file in ([], ["-"]):
            result = self.invoke("--scalar", "ok", "/x", *file, data=b'{"--scalar":"ok","/x":1}')
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, b"1\n", b"lines=1 matched=1 emitted=1 errors=0\n"))

    @unittest.skipUnless(sys.platform == "linux", "requires support for a 64 KiB argument")
    def test_scalar_limit_counts_surrounding_whitespace(self):
        scalar = " " * 65534 + "1"
        result = self.invoke("--scalar", "/k", scalar, "/id", "-", data=b'{"k":1,"id":7}')
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, b"7\n", b"lines=1 matched=1 emitted=1 errors=0\n"))
        result = self.invoke("--scalar", "/k", scalar + " ", "/id", "missing.jsonl")
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertIn(b"usage: jsonl_query", result.stderr)
