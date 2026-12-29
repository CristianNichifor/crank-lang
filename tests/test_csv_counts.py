"""Check the CSV column pipeline at stream, storage and output boundaries."""
from collections import Counter
import csv
import io
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time
import unittest

from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'applications/csv_counts/main.crk'
CRANK = [sys.executable, ROOT / 'crank']
USAGE = b'usage: csv_counts [--delimiter CHAR] [--fields N] [--column N | --header NAME] [--top N] | csv_counts --merge [--delimiter CHAR] [--top N]\n'


def reference(data, fields=None, *, column=1, header=None, merge=False, top=None, delimiter=','):
    """Use Python's CSV codec on well-formed input, mapping each byte to one character."""
    if header is not None and not data:
        return 1, b'', b'record 1: expected a header row\n'
    expected = 2 if merge else fields
    counts = Counter()
    source = io.StringIO(data.decode('latin1'), newline='')
    for record, row in enumerate(csv.reader(source, strict=True, delimiter=delimiter), 1):
        # Crank treats a blank line as a record with one empty field.
        row = row or ['']
        if header is not None and record == 1:
            names = []
            for field, name in enumerate(row, 1):
                try:
                    names.append(name.encode('latin1').decode('utf8'))
                except UnicodeDecodeError:
                    return 1, b'', f'record 1 field {field}: invalid UTF-8\n'.encode()
        if expected == 0:
            expected = len(row)
        if expected is not None and len(row) != expected:
            field = min(expected, len(row)) + 1
            return 1, b'', f'record {record} field {field}: expected {expected} fields, got {len(row)}\n'.encode()
        if header is not None and record == 1:
            if header not in names:
                return 1, b'', b'record 1: selected header missing\n'
            column = names.index(header) + 1
            if header in names[column:]:
                duplicate = names.index(header, column) + 1
                return 1, b'', (f'record 1 field {duplicate}: duplicate selected header '
                                f'(first at field {column})\n').encode()
            continue
        if column > len(row):
            return 1, b'', f'record {record} field {column}: selected column missing\n'.encode()
        key = row[column - 1]
        amount = 1
        if merge:
            number = row[1].encode('latin1')
            if not number.isdigit() or not 1 <= int(number) < 2 ** 64:
                return 1, b'', f'record {record} field 2: expected a positive u64 count\n'.encode()
            amount = int(number)
        counts[key] += amount
        if counts[key] >= 2 ** 64:
            return 1, b'', f'record {record} field 2: group count exceeds u64\n'.encode()
    output = io.StringIO(newline='')
    if top is None:
        rows = sorted(counts.items())
    else:
        # Latin-1 maps byte order to character order, even for UTF-8 keys.
        rows = sorted(counts.items(), key=lambda row: (-row[1], row[0]))[:top]
    csv.writer(output).writerows(rows)
    return 0, output.getvalue().encode('latin1'), b''


class CsvCountsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        out = Path(folder.name) / 'app'
        subprocess.run([*CRANK, 'build', APP, '--target', 'native', '--native-artifact', 'exe',
                        '-o', out], check=True, capture_output=True, timeout=120)
        cls.program = out / host_target().program_name

    def test_examples(self):
        for data, expected in [(b'', b''), (b',\n\n,,', b',3\r\n'),
                               (APP.with_name('orders.csv').read_bytes(),
                                APP.with_name('expected.csv').read_text().replace('\n', '\r\n').encode())]:
            with self.subTest(data=data):
                proc = subprocess.run([self.program], input=data, capture_output=True, timeout=30)
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, expected, b''))

    def check_native(self, data, args, expected):
        proc = subprocess.run([self.program, *args], input=data, capture_output=True, timeout=30)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), expected)
        return proc.stdout

    def test_csv_width_policy_against_independent_reader(self):
        cases = [
            b'', b'\n\r\n""', b',\n,,\r\n', b'a,b\n\n', b'\nfirst,second',
            b'a,\r\nb,\nc,', b'"x,y","a\r\nb"\n"z""z",\xff\x00\nlast',
            b'a,"\r\n"\r\nb,c,d,e\nwrong', b'\xc3\xa9,"\xff,\x00"\na,\x80',
            b'key,' + b',' * 255,
        ]
        for data in cases:
            for width in (None, 0, 2):
                with self.subTest(data=data, width=width):
                    args = [] if width is None else ['--fields', str(width)]
                    self.check_native(data, args, reference(data, width))

    def test_delimiter_in_quoted_header_and_key_across_reads(self):
        prefix = b'id;"city;name,full"\r\n'
        data = prefix + b'x' * (1020 - len(prefix)) + b';"a"";,b"\r\n2;"a"";,b"'
        self.assertEqual(data[1023:1025], b'""')
        expected = reference(data, 0, header='city;name,full', delimiter=';')
        self.assertEqual(expected, (0, b'"a"";,b",2\r\n', b''))
        self.check_backends(data, *expected, steps=600000,
                            args=['--header', 'city;name,full', '--delimiter', ';', '--fields', '0'])

    def test_first_duplicate_header_spans_reads_and_precedes_another_match(self):
        data = b'id;city;' + (b'x' * 255 + b';') * 3 + b'y' * 243 + b';"city";city'
        self.assertEqual(data[1023:1025], b'ty')
        expected = reference(data, header='city', delimiter=';')
        self.assertEqual(expected, (1, b'', b'record 1 field 7: duplicate selected header (first at field 2)\n'))
        self.check_backends(data, *expected, steps=600000, args=['--header', 'city', '--delimiter', ';'])

    def test_input_delimiter_keeps_comma_output(self):
        cases = [
            (b'a,b\t1\n"c\td"\t2\na,b', '\t', [], {}),
            (b'1|x,y\n2|"a|b"\n3|', '|', ['--column', '2'], dict(column=2)),
            (b'k,1\nk,2', ',', [], {}),
            (b'a;b\nc', ';', ['--fields', '0'], dict(fields=0)),
            (b'"a;b";2\na,b;4\n"a;b";3', ';', ['--merge', '--top', '1'], dict(merge=True, top=1)),
            (b'key1"11"', '1', ['--merge'], dict(merge=True)),
            (b'key;1,2', ';', ['--merge'], dict(merge=True)),
            (b'id;city,name', ';', ['--header', 'city,name'], dict(header='city,name')),
        ]
        for data, delimiter, args, options in cases:
            with self.subTest(data=data, delimiter=delimiter):
                self.check_native(data, ['--delimiter', delimiter, *args],
                                  reference(data, delimiter=delimiter, **options))

    def test_invalid_delimiter_arguments(self):
        for suffix in ([], [''], [';|'], ['é'], ['"'], ['\r'], ['\n'], ['\x7f'], [',', '--delimiter', ';']):
            with self.subTest(suffix=suffix):
                self.check_native(b'a,b', ['--delimiter', *suffix], (2, b'', USAGE))

    def test_width_at_argument_limits(self):
        for width in ('0002', '4294967295'):
            self.check_native(b'a,b', ['--fields', width], reference(b'a,b', int(width)))
        for args in (['--fields'], ['--fields', '4294967296'], ['--fields', '-1'],
                     ['--fields', '+2'], ['--fields', '2x'], ['--merge', '--fields', '2']):
            with self.subTest(args=args):
                self.check_native(b'a,1', args, (2, b'', USAGE))

    def test_selected_column_against_independent_reader(self):
        cases = [
            (b'a,1\nb,1,c\r\n\xff,"a,\r\nb"\nz,', 2, None),
            (b'k,"a""b",\xff\x00\n,\xc3\xa9,end\n,"",tail', 2, 0),
            (b'a,b,\nc,d,\ne,f,""\n', 3, 3),
            (b'first,"two\nlines",three\r\nonly', 3, None),
            (b'first,"two\nlines",three\r\nonly', 3, 0),
            (b'a,b\n\n', 2, 2),
            (b'a,b,c', 4, 2),
            (b'a,b', 3, 2),
            (b'', 3, 2),
            (b'\n\n', 1, None),
            (b',' * 1023 + b'tail', 1024, None),
            (b'a,b', 4294967295, None),
        ]
        for data, column, width in cases:
            args = ['--column', str(column)]
            if width is not None:
                args.extend(['--fields', str(width)])
            with self.subTest(data=data[:40], column=column, width=width):
                self.check_native(data, args, reference(data, width, column=column))

    def test_header_against_independent_reader(self):
        cases = [
            (b'', 'city', 0),
            (b'\ncity', 'city', None),
            (b'city', 'city', None),
            (b',city,\r\n', 'city', 3),
            (b'City,city,City\nA,B,C\nD,B\nE,,F', 'city', None),
            (b'city ,City\na,b', 'city', None),
            (b'city,"city"\na,b', 'city', 0),
            (b'city,city', 'city', 3),
            (b'a,b,c', 'city', 2),
            (b'city,\xff', 'city', 3),
            (b'"a\r\nb",key\n1,"q,q"\r\n2', 'key', None),
            (b'"a\r\nb",key\n1,"q,q"\r\n2', 'key', 0),
            (b'"a\r\nb",key\n1,"q,q"\r\n2', 'a\r\nb', None),
            (b'a,"b,c"\n\xff,"x""y"\n\x00,"x\r\ny"', 'b,c', 2),
            ('e\u0301,é\nfirst,second'.encode(), 'é', 0),
            ('é'.encode() * 128 + b',b\nvalue,ignored', 'é' * 128, None),
        ]
        for data, header, width in cases:
            args = ['--header', header]
            if width is not None:
                args.extend(['--fields', str(width)])
            with self.subTest(data=data[:40], header=header, width=width):
                self.check_native(data, args, reference(data, width, header=header))

    def test_header_across_chunks_then_skip_large_body_fields(self):
        # The quoted name crosses a block and the first body row starts
        # inside the same block that ends the header.
        data = (b'x' * 254 + b',') * 4 + b'"ab""c"\r\n'
        data += b'y' * 1100 + b',,,,key\n,,,,key'
        self.assertEqual(data[1023:1025], b'""')
        expected = reference(data, 0, header='ab"c')
        self.assertEqual(expected, (0, b'key,2\r\n', b''))
        self.check_backends(data, *expected, args=['--fields', '0', '--header', 'ab"c'], steps=600000)

    def test_header_syntax_position_survives_refill_and_embedded_newline(self):
        # The closing quote is the final byte of a full block. The repeated
        # header name must not hide a later grammar error.
        prefix = b'key;key;' + (b'a' * 252 + b';') * 4 + b'"a\n"'
        self.assertEqual(len(prefix), 1024)
        args = ['--header', 'key', '--delimiter', ';']
        self.check_backends(prefix + b'x', 1, b'',
                            b'record 1 field 7 byte 1025: unexpected byte after a closing CSV quote\n',
                            args=args, steps=600000)
        self.check_native(prefix + b'\r', args,
                          (1, b'', b'record 1 field 7 byte 1026: expected LF after CSV record CR\n'))
        self.check_native(b'key;"' + b'a' * 255 + b'""""', args,
                          (1, b'', b'record 1 field 2 byte 264: CSV field exceeds scratch space\n'))

    def test_header_validation_and_no_partial_output(self):
        for data, reason in [(b'key,' + b'x' * 257, b'CSV field'),
                             (b'key,key,"unfinished', b'unterminated'),
                             (b'key,other\nok,a\nnext,"unfinished', b'unterminated'),
                             (b'key,other\nok,a\n\xff,b', b'UTF-8'),
                             (b'key,other\nok,a\n' + b'x' * 257, b'CSV field')]:
            with self.subTest(data=data[:40]):
                proc = subprocess.run([self.program, '--header', 'key'], input=data,
                                      capture_output=True, timeout=30)
                self.assertEqual((proc.returncode, proc.stdout), (1, b''))
                self.assertIn(reason, proc.stderr)

    def test_header_arguments(self):
        invalid = [['--header'], ['--header', ''], ['--header', 'é' * 128 + 'x'],
                   ['--header', 'k', '--header', 'k'], ['--header', 'k', '--column', '1'],
                   ['--column', '1', '--header', 'k'], ['--merge', '--header', 'k'],
                   ['--header', 'k', '--merge']]
        if sys.platform != 'win32':
            invalid.append(['--header', b'\xff'])
        for args in invalid:
            with self.subTest(args=args):
                self.check_native(b'k\na', args, (2, b'', USAGE))

    def test_selected_key_across_chunks_with_large_skipped_fields(self):
        # The doubled quote crosses the first 1024-byte boundary. The last
        # row ends at EOF and has an oversized quoted field after the key.
        data = b'x' * 1020 + b',"a""b",tail\r\n\xff,"a""b","' + b'x\r\n' * 350 + b'"'
        self.assertEqual(data[1023:1025], b'""')
        expected = reference(data, 0, column=2)
        self.assertEqual(expected, (0, b'"a""b",2\r\n', b''))
        self.check_backends(data, *expected, args=['--fields', '0', '--column', '0002'], steps=300000)

    def test_column_capacity_and_skipped_field_validation(self):
        key = b'x' * 256
        args = ['--column', '2']
        self.check_native(b'a,' + key, args, (0, key + b',1\r\n', b''))
        for data, reason in [(b'a,' + key + b'y', b'CSV field'), (b'a,\xff', b'UTF-8'),
                             (b'a,b,"unfinished', b'unterminated'), (b'"unfinished', b'unterminated'),
                             (b'a"b,c', b'quote inside'), (b'a,b,tail\r', b'expected LF')]:
            with self.subTest(reason=reason, data=data[:40]):
                proc = subprocess.run([self.program, *args], input=b'row,ok\n' + data,
                                      capture_output=True, timeout=30)
                self.assertEqual((proc.returncode, proc.stdout), (1, b''))
                self.assertIn(reason, proc.stderr)
        # Explicit selection relaxes the scratch limit for skipped fields.
        data = b'key,' + b'x' * 257
        self.check_native(data, ['--column', '1'], reference(data))

    def test_column_arguments_and_exclusive_merge(self):
        for args in (['--column'], ['--column', '0'], ['--column', '4294967296'],
                     ['--column', '+2'], ['--column', '-1'], ['--column', '2x'],
                     ['--column', '1', '--column', '1'], ['--fields', '2', '--fields', '2'],
                     ['--merge', '--column', '1'], ['--column', '1', '--merge']):
            with self.subTest(args=args):
                self.check_native(b'a,1', args, (2, b'', USAGE))

    def test_width_after_split_crlf_counts_records_instead_of_physical_lines(self):
        # The quoted CRLF adds a physical line. The final row has no newline.
        prefix = (b'z,' + b'x' * 252 + b'\n') * 3 + b'z,"' + b'x' * 248 + b'\r\n"\n'
        self.assertEqual(len(prefix), 1020)
        data = prefix + b'a,b\r\n"x""y"'
        self.assertEqual(data[1023:1025], b'\r\n')
        expected = reference(data, 0)
        self.assertEqual(expected, (1, b'', b'record 6 field 2: expected 2 fields, got 1\n'))
        self.check_backends(data, *expected, args=['--fields', '0'])

    def test_top_orders_decoded_keys_and_breaks_cutoff_ties(self):
        data = b'\xc3\xa9\nz\n"a,a"\n"b""b"\nz\n"a,a"\n"b""b"\n\n\n\xc3\xa9\nlast\nlast\nlast'
        expected = reference(data, top=3)
        self.assertEqual(expected, (0, b'last,3\r\n,2\r\n"a,a",2\r\n', b''))
        self.check_backends(data, *expected, args=['--top', '0003'], steps=300000)
        for limit in (0, 1, 5, 6, 4294967295):
            with self.subTest(limit=limit):
                self.check_native(data, ['--top', str(limit)], reference(data, top=limit))
        self.check_native(b'', ['--top', '1'], reference(b'', top=1))

    def test_top_compares_merged_counts_as_unsigned_before_truncating(self):
        data = (b'z,9223372036854775808\na,9223372036854775807\n'
                b'b,18446744073709551615\nz,9223372036854775807')
        expected = reference(data, merge=True, top=2)
        self.assertEqual(expected, (0, b'b,18446744073709551615\r\nz,18446744073709551615\r\n', b''))
        for args in (['--top', '2', '--merge'], ['--merge', '--top', '2']):
            self.check_native(data, args, expected)

    def test_top_applies_after_selection_and_validation(self):
        data = b'id,category\n1,a\n2,b\n3,b'
        self.check_native(data, ['--top', '1', '--fields', '0', '--header', 'category'],
                          reference(data, 0, header='category', top=1))
        self.check_native(data, ['--column', '2', '--top', '1', '--fields', '2'],
                          reference(data, 2, column=2, top=1))
        for args, source, options in [
            (['--fields', '2'], data + b'\n4', dict(fields=2)),
            (['--column', '2'], data + b'\n4', dict(column=2)),
            (['--header', 'unknown'], data, dict(header='unknown')),
            (['--merge'], b'a,5\nb,0', dict(merge=True)),
            (['--merge'], b'a,18446744073709551615\na,1', dict(merge=True)),
        ]:
            with self.subTest(args=args, source=source):
                self.check_native(source, [*args, '--top', '0'], reference(source, top=0, **options))

    def test_top_keeps_all_groups_until_eof(self):
        full = b''.join(b'%04d\n' % i for i in range(1024)) + b'1023\n'
        self.check_native(full, ['--top', '1'], reference(full, top=1))
        self.check_native(full + b'new', ['--top', '0'],
                          (1, b'', b'record 1026 field 1: more than 1024 distinct keys\n'))

    def test_group_limit_still_validates_selected_key(self):
        full = b'id,key\r\n' + b''.join(b',%04d\r\n' % i for i in range(1024))
        for key, message in [(b'new', b'more than 1024 distinct keys'), (b'\xff', b'invalid UTF-8')]:
            with self.subTest(key=key):
                self.check_native(full + b'"a\r\nb",' + key, ['--header', 'key', '--top', '0'],
                                  (1, b'', b'record 1026 field 2: ' + message + b'\n'))

    def test_merge_overflow_after_split_crlf_counts_logical_records(self):
        key = b'"a\r\nb""c"'
        first = key + b',18446744073709551615'
        # Four padding rows put the record terminator across the 1024-byte read boundary.
        padding = (b'p' * 246 + b',1\r\n') * 3
        padding += b'q' * (1023 - len(padding) - len(first) - 4) + b',1\r\n'
        data = padding + first + b'\r\n' + key + b',1'
        self.assertEqual(data[1023:1025], b'\r\n')
        expected = reference(data, merge=True, top=0)
        self.assertEqual(expected, (1, b'', b'record 6 field 2: group count exceeds u64\n'))
        self.check_backends(data, *expected, args=['--merge', '--top', '0'], steps=600000)

    def test_top_arguments(self):
        for suffix in ([], [''], ['+1'], ['-1'], ['1x'], ['4294967296'], ['0', '--top', '1'],
                       ['1', '--merge', '--fields', '2'], ['1', '--merge', '--merge']):
            with self.subTest(suffix=suffix):
                self.check_native(b'a,1', ['--top', *suffix], (2, b'', USAGE))

    def test_merge_imports_counts_from_two_independent_runs(self):
        parts = [b'"x\ny",1\r\n,\n"a""b",\xff', b',\n"x\ny",\x00\n"x\ny",']
        reports = [self.check_native(data, [], reference(data)) for data in parts]
        merged = b''.join(reports)
        expected = reference(b'\n'.join(parts))
        self.assertEqual(reference(merged, merge=True), expected)
        self.check_backends(merged, *expected, args=['--merge'])

    def test_merge_boundaries_and_precedence(self):
        limit = b'18446744073709551615'
        cases = [b'', b'a,00001\na,"002"\r\nb,' + limit, b'a,' + limit + b'\na,1',
                 b'a,1\nb,invalid,3', b'a,1\n"b\nc"', b'a,1\nb,18446744073709551616']
        cases.extend(b'"x\r\ny",1\r\nb,' + bad for bad in (b'', b'0', b'-1', b'+1', b' 2', b'2\x00', b'\xff'))
        for data in cases:
            with self.subTest(data=data):
                self.check_native(data, ['--merge'], reference(data, merge=True))

    def test_input_errors_locate_logical_records_and_known_fields(self):
        prefix = b'id;city\r\n1;"line\nbreak"\r\n'
        header = ['--header', 'city', '--delimiter', ';']
        cases = [
            (prefix + b'2;\xff', header, b'record 3 field 2: invalid UTF-8'),
            (prefix + b'2;ok;"bad"x', header, b'record 3 byte 11: unexpected byte after a closing CSV quote'),
            (prefix + b'2;' + b'a' * 257, header, b'record 3 field 2 byte 259: CSV field exceeds scratch space'),
            (b'a,1\nb,"unfinished', ['--merge'], b'record 2 field 2 byte 14: unterminated quoted CSV field'),
            (b'a,1\n\xff,2', ['--merge'], b'record 2 field 1: invalid UTF-8'),
            (b'key,\xff', ['--header', 'key'], b'record 1 field 2: invalid UTF-8'),
            (b'k,v\nx,y,\r', [], b'record 2 field 3 byte 6: expected LF after CSV record CR'),
        ]
        for data, args, expected in cases:
            with self.subTest(data=data[:40], args=args):
                self.check_native(data, args, (1, b'', expected + b'\n'))

    def test_selector_syntax_positions_span_blocks_and_reset_at_record_boundaries(self):
        args = ['--column', '1']
        prefix = b'ok,"a\r\nb"\r\n'
        row = b'key,"' + b'x' * 1024 + b'\n"'
        self.check_backends(prefix + row + b'?', 1, b'',
                            b'record 2 byte 1032: unexpected byte after a closing CSV quote\n',
                            args=args, steps=600000)
        for data, reason in [(b'v,"a\nb', b'unterminated quoted CSV field'),
                             (b'v,tail\r', b'expected LF after CSV record CR')]:
            with self.subTest(data=data):
                location = b'record 3 byte %d: ' % (len(data) + 1)
                self.check_native(prefix + row + b'\n' + data, args, (1, b'', location + reason + b'\n'))

    def test_malformed_csv_precedes_width_or_count_errors(self):
        for args in (['--fields', '2'], ['--merge'], ['--top', '0']):
            with self.subTest(args=args):
                proc = subprocess.run([self.program, *args], input=b'a,1\nb,invalid,"unfinished',
                                      capture_output=True, timeout=30)
                self.assertEqual((proc.returncode, proc.stdout), (1, b''))
                self.assertIn(b'unterminated', proc.stderr)

    def test_quote_pair_straddles_chunk_then_eof_in_first_field(self):
        # Four 255-byte rows and three bytes put the first quote of the pair at offset 1023.
        data = (b'z,' + b'x' * 252 + b'\n') * 4 + b'"ab""c",ok\r\n"line\nbreak",ok\n"ab""c"'
        expected = b'"ab""c",2\r\n"line\nbreak",1\r\nz,4\r\n'
        self.check_backends(data, 0, expected)

    def test_field_exceeds_limit_on_first_byte_of_next_chunk(self):
        # The first chunk ends with an exactly full field after three complete records.
        data = (b'z,' + b'x' * 253 + b'\n') * 3 + b'a' * 256
        self.assertEqual(len(data), 1024)
        self.check_backends(data + b'b', 1, b'', b'record 4 field 1 byte 257: CSV field exceeds scratch space')

    def test_record_cr_at_end_of_chunk_needs_lf(self):
        data = (b'z,' + b'x' * 252 + b'\n') * 4 + b'a,b\r'
        self.assertEqual(len(data), 1024)
        self.check_backends(data + b'\n', 0, b'a,1\r\nz,4\r\n')
        self.check_backends(data, 1, b'', b'record 5 field 2 byte 5: expected LF after CSV record CR')

    def check_backends(self, data, status, expected, diagnostic=None, *, args=(), steps=None):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                command = [*CRANK, 'run', '--backend', backend]
                if backend == 'interpreter' and steps is not None:
                    command.extend(['--steps', str(steps)])
                command.append(APP)
                if args:
                    command.extend(['--', *args])
                proc = subprocess.run(command, input=data, capture_output=True, timeout=120)
                self.assertEqual((proc.returncode, proc.stdout), (status, expected), proc.stderr)
                if args:
                    errors = proc.stderr
                    if backend == 'interpreter':
                        errors = re.sub(rb'\[[\d.]+ ms(?:; \d+ tokens)?; \d+ interpreter steps\]\r?\n\Z', b'', errors)
                    self.assertEqual(errors, diagnostic)
                elif diagnostic:
                    self.assertIn(diagnostic, proc.stderr)

    def test_short_transfer_failures_on_each_backend(self):
        result = subprocess.run([*CRANK, 'test', APP, '--filter', 'failed CSV', '--backend', 'all'],
                                capture_output=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count(b'5/5 tests passed'), 4, result.stdout)

    def test_bad_input_never_emits_a_partial_report(self):
        cases = [(b'ok,1\nbad,"foo', b'unterminated'),
                 (b'ok,' + b'x' * 257, b'CSV field'),
                 (b'\xff,1', b'UTF-8'),
                 (b''.join(b'%d\n' % i for i in range(1025)), b'1024 distinct keys')]
        for data, why in cases:
            with self.subTest(reason=why):
                proc = subprocess.run([self.program], input=data, capture_output=True, timeout=30)
                self.assertEqual((proc.returncode, proc.stdout), (1, b''))
                self.assertIn(why, proc.stderr)

    def test_full_table_accepts_duplicate_and_drains_through_a_pipe(self):
        keys = [b'%04d' % i + b'x' * 252 for i in range(1024)]
        expected = b''.join(k + (b',2\r\n' if k == keys[0] else b',1\r\n') for k in keys)
        with tempfile.TemporaryFile() as source:
            source.write(b'\n'.join([*reversed(keys), keys[0]]))
            source.seek(0)
            # Keep the Linux pipe smaller than the report and wait for output before draining.
            limits = {'pipesize': 4096} if sys.platform == 'linux' and sys.version_info >= (3, 10) else {}
            with subprocess.Popen([self.program], stdin=source, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, **limits) as proc:
                try:
                    if limits:
                        import fcntl
                        import termios

                        # Readability alone only proves that the first write succeeded.
                        # Wait until even one more 260-byte row cannot fit.
                        capacity = fcntl.fcntl(proc.stdout, fcntl.F_GETPIPE_SZ)
                        self.assertLess(capacity, len(expected))
                        deadline = time.monotonic() + 30
                        while True:
                            pending = fcntl.ioctl(proc.stdout, termios.FIONREAD, bytes(4))
                            if capacity - struct.unpack('i', pending)[0] < len(keys[0]) + 4:
                                break
                            self.assertIsNone(proc.poll())
                            self.assertLess(time.monotonic(), deadline, 'pipe did not fill')
                            time.sleep(0.01)
                        self.assertIsNone(proc.poll())
                    output, err = proc.communicate(timeout=30)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                self.assertEqual((proc.returncode, err), (0, b''))
                self.assertEqual(output, expected)
