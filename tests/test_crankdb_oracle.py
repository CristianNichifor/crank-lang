"""Cross-check the wide scan oracle without compiling or timing any application."""
import unittest

from tools.bench.crankdb_oracle import expected


class WideScanOracleTests(unittest.TestCase):
    def test_exact_wire_format(self):
        self.assertEqual(expected(1), b"1\n1500\n1\n1\n1\n763050\n574656110\n")

    def test_direct_scan_and_repeated_pages(self):
        # Directly enumerate one period, including column and row wraps.
        # Save running sums so large boundaries need no large fixture.
        prefixes = [(0, 0, 0)]
        selected = total = weighted = 0
        for row in range(1024):
            keep = (row * 17 + 7) % 1024 < 256
            selected += int(keep)
            for column in range(1500):
                value = (row * 17 + column * 31 + 7) % 1024
                total += value
                if keep:
                    weighted += value * (column + 1)
            prefixes.append((selected, total, weighted))
        self.assertEqual(selected, 256)
        self.assertEqual(total, 1500 * sum(range(1024)))

        for rows in (1, 14, 15, 16, 60, 61, 255, 256, 257, 1023, 1024, 1025,
                     65535, 65536, 65537, 99_999_999, 100_000_000):
            with self.subTest(rows=rows):
                repeats, remainder = divmod(rows, 1024)
                sums = [repeats * full + part for full, part in zip(prefixes[-1], prefixes[remainder])]
                fields = [rows, 1500, 1 + (rows - 1) // 65536, 1 + (rows - 1) // 256, *sums]
                self.assertEqual(expected(rows), b"".join(b"%d\n" % field for field in fields))
                self.assertLess(max(sums), 2**64)

    def test_invalid_counts(self):
        for rows in (0, -1, 100_000_001, True, False, 1.0, "1", b"1", None):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                expected(rows)
