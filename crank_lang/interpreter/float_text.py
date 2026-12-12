"""Shortest round-trip float text: a Python mirror of core/format_float.

The interpreter prints floats with this module. Each function mirrors the
Crank function of the same name, and the power-of-five tables come from
tools/gen_pow5_tables.py, the generator that writes the Crank tables, so
both read one table definition. tests/test_float_text.py checks the mirror
against Python repr and against the Crank source compiled to Direct Wasm.
"""
import importlib.util
import math
import struct
from pathlib import Path

MASK = (1 << 64) - 1


def _load_tables():
    path = Path(__file__).resolve().parents[2] / "tools" / "gen_pow5_tables.py"
    spec = importlib.util.spec_from_file_location("gen_pow5_tables", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.inverse_table(), module.split_table()


POW5_INVERSE, POW5_SPLIT = _load_tables()


def pow5_bits(e): return ((e * 1217359) >> 19) + 1
def log10_pow2(e): return (e * 78913) >> 18
def log10_pow5(e): return (e * 732923) >> 20


def pow5_factor(value):
    count = 0
    while value % 5 == 0:
        value //= 5
        count += 1
    return count


def mul_shift64(m, multiplier, shift):
    # Exact form of the Crank mul_wide/add_carry sequence, truncated to u64.
    return ((m * multiplier) >> shift) & MASK


def mul_shift32(m, factor, shift):
    low = m * (factor & 0xFFFFFFFF)
    high = m * (factor >> 32)
    return (((low >> 32) + high) & MASK) >> (shift - 32)


def append_f64_bits(out, bits):
    negative = (bits >> 63) != 0
    biased = (bits >> 52) & 2047
    mantissa = bits & 4503599627370495
    if biased == 2047:
        if mantissa:
            out.append("nan")
            return
        out.append("-inf" if negative else "inf")
        return
    if negative: out.append("-")
    if biased == 0 and mantissa == 0:
        out.append("0.0")
        return
    if biased == 0:
        append_f64_finite(out, mantissa, -1076, True)
        return
    append_f64_finite(out, mantissa + 4503599627370496, biased - 1077, mantissa != 0 or biased <= 1)


def append_f32_bits(out, bits):
    negative = (bits >> 31) != 0
    biased = (bits >> 23) & 255
    mantissa = bits & 8388607
    if biased == 255:
        if mantissa:
            out.append("nan")
            return
        out.append("-inf" if negative else "inf")
        return
    if negative: out.append("-")
    if biased == 0 and mantissa == 0:
        out.append("0.0")
        return
    if biased == 0:
        append_f32_finite(out, mantissa, -151, True)
        return
    append_f32_finite(out, mantissa + 8388608, biased - 152, mantissa != 0 or biased <= 1)


def append_f64_finite(out, m2, e2, narrow_low):
    e = e2 + 2
    if -52 <= e <= 0:
        shift = -e
        if m2 & ((1 << shift) - 1) == 0:
            out.append(str(m2 >> shift) + ".0")
            return
    even = (m2 & 1) == 0
    mv = 4 * m2
    mm_shift = 1 if narrow_low else 0
    vm_trailing_zeros = vr_trailing_zeros = False
    if e2 >= 0:
        q = log10_pow2(e2)
        if e2 > 3: q -= 1
        e10 = q
        k = 125 + pow5_bits(q) - 1
        i = -e2 + q + k
        power = POW5_INVERSE[q]
        vr = mul_shift64(mv, power, i)
        vp = mul_shift64(mv + 2, power, i)
        vm = mul_shift64(mv - 1 - mm_shift, power, i)
        if q <= 21:
            if mv % 5 == 0:
                vr_trailing_zeros = pow5_factor(mv) >= q
            elif even:
                vm_trailing_zeros = pow5_factor(mv - 1 - mm_shift) >= q
            elif pow5_factor(mv + 2) >= q:
                vp -= 1
    else:
        q = log10_pow5(-e2)
        if -e2 > 1: q -= 1
        e10 = q + e2
        i = -e2 - q
        k = pow5_bits(i) - 125
        j = q - k
        power = POW5_SPLIT[i]
        vr = mul_shift64(mv, power, j)
        vp = mul_shift64(mv + 2, power, j)
        vm = mul_shift64(mv - 1 - mm_shift, power, j)
        if q <= 1:
            vr_trailing_zeros = True
            if even: vm_trailing_zeros = mm_shift == 1
            else: vp -= 1
        elif q < 63:
            vr_trailing_zeros = (mv & ((1 << q) - 1)) == 0
    value, removed = shortest_digits(vr, vp, vm, even, vm_trailing_zeros, vr_trailing_zeros, 0)
    append_decimal(out, value, e10 + removed)


def append_f32_finite(out, m2, e2, narrow_low):
    even = (m2 & 1) == 0
    mv = 4 * m2
    mm_shift = 1 if narrow_low else 0
    vm_trailing_zeros = vr_trailing_zeros = False
    last_removed = 0
    if e2 >= 0:
        q = log10_pow2(e2)
        e10 = q
        k = 61 + pow5_bits(q) - 1
        i = -e2 + q + k
        factor = (POW5_INVERSE[q] >> 64) + 1
        vr = mul_shift32(mv, factor, i)
        vp = mul_shift32(mv + 2, factor, i)
        vm = mul_shift32(mv - 1 - mm_shift, factor, i)
        if q != 0 and (vp - 1) // 10 <= vm // 10:
            l = 61 + pow5_bits(q - 1) - 1
            last_removed = mul_shift32(mv, (POW5_INVERSE[q - 1] >> 64) + 1, -e2 + q - 1 + l) % 10
        if q <= 9:
            if mv % 5 == 0:
                vr_trailing_zeros = pow5_factor(mv) >= q
            elif even:
                vm_trailing_zeros = pow5_factor(mv - 1 - mm_shift) >= q
            elif pow5_factor(mv + 2) >= q:
                vp -= 1
    else:
        q = log10_pow5(-e2)
        e10 = q + e2
        i = -e2 - q
        k = pow5_bits(i) - 61
        j = q - k
        factor = POW5_SPLIT[i] >> 64
        vr = mul_shift32(mv, factor, j)
        vp = mul_shift32(mv + 2, factor, j)
        vm = mul_shift32(mv - 1 - mm_shift, factor, j)
        if q != 0 and (vp - 1) // 10 <= vm // 10:
            j1 = q - 1 - (pow5_bits(i + 1) - 61)
            last_removed = mul_shift32(mv, POW5_SPLIT[i + 1] >> 64, j1) % 10
        if q <= 1:
            vr_trailing_zeros = True
            if even: vm_trailing_zeros = mm_shift == 1
            else: vp -= 1
        elif q < 31:
            vr_trailing_zeros = (mv & ((1 << (q - 1)) - 1)) == 0
    value, removed = shortest_digits(vr, vp, vm, even, vm_trailing_zeros, vr_trailing_zeros, last_removed)
    append_decimal(out, value, e10 + removed)


def shortest_digits(vr, vp, vm, accept_bounds, vm_trailing_zeros, vr_trailing_zeros, last_removed):
    removed = 0
    if vm_trailing_zeros or vr_trailing_zeros:
        while vp // 10 > vm // 10:
            vm_trailing_zeros = vm_trailing_zeros and vm % 10 == 0
            vr_trailing_zeros = vr_trailing_zeros and last_removed == 0
            last_removed = vr % 10
            vr //= 10; vp //= 10; vm //= 10
            removed += 1
        if vm_trailing_zeros:
            while vm % 10 == 0:
                vr_trailing_zeros = vr_trailing_zeros and last_removed == 0
                last_removed = vr % 10
                vr //= 10; vp //= 10; vm //= 10
                removed += 1
        if vr_trailing_zeros and last_removed == 5 and vr % 2 == 0: last_removed = 4
        value = vr
        if (vr == vm and (not accept_bounds or not vm_trailing_zeros)) or last_removed >= 5: value += 1
        return value, removed
    while vp // 10 > vm // 10:
        last_removed = vr % 10
        vr //= 10; vp //= 10; vm //= 10
        removed += 1
    value = vr
    if vr == vm or last_removed >= 5: value += 1
    return value, removed


def append_decimal(out, value, exponent):
    digits = str(value)
    count = len(digits)
    k = exponent + count
    if -4 < k <= 16:
        if k <= 0:
            out.append("0." + "0" * -k + digits)
        elif k >= count:
            out.append(digits + "0" * (k - count) + ".0")
        else:
            out.append(digits[:k] + "." + digits[k:])
    else:
        lead = digits[0] + ("." + digits[1:] if count > 1 else "")
        e = k - 1
        out.append(lead + "e" + ("-" if e < 0 else "+") + ("%02d" % abs(e)))


def float_text(value, width):
    """The text core/format_float appends for value as an f32 (width 32) or f64."""
    out = []
    if width == 32:
        append_f32_bits(out, struct.unpack("<I", struct.pack("<f", value))[0])
    else:
        append_f64_bits(out, struct.unpack("<Q", struct.pack("<d", value))[0])
    return "".join(out)
