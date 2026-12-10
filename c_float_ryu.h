/* Ryu shortest round-trip float text: a C mirror of core/format_float (and of float_text.py),
   function for function, reading the tables tools/gen_pow5_tables.py writes. The C backend
   includes this file, and those tables, only when the program prints a float. */
#define UNI_PRINTS_FLOATS 1
static int uni_ryu_pow5_bits(int e) { return ((e * 1217359) >> 19) + 1; }
static int uni_ryu_log10_pow2(int e) { return (e * 78913) >> 18; }
static int uni_ryu_log10_pow5(int e) { return (e * 732923) >> 20; }
static int uni_ryu_pow5_factor(uni_u64 value) {
    int count = 0;
    while (value % 5 == 0) { value /= 5; ++count; }
    return count;
}
/* 64x64 -> 128 on 32-bit halves: Wasm has no compiler-rt for unsigned __int128. */
static uni_u64 uni_ryu_mul128(uni_u64 a, uni_u64 b, uni_u64 *high) {
    uni_u64 a_low = a & 0xffffffffu, a_high = a >> 32, b_low = b & 0xffffffffu, b_high = b >> 32;
    uni_u64 low_low = a_low * b_low, mid1 = a_high * b_low + (low_low >> 32);
    uni_u64 mid2 = a_low * b_high + (mid1 & 0xffffffffu);
    *high = a_high * b_high + (mid1 >> 32) + (mid2 >> 32);
    return (mid2 << 32) | (low_low & 0xffffffffu);
}
/* (m * (power[1] << 64 | power[0])) >> shift for 64 < shift < 128, which every Ryu call meets. */
static uni_u64 uni_ryu_mul_shift64(uni_u64 m, const uni_u64 *power, int shift) {
    uni_u64 high0, high1, low1 = uni_ryu_mul128(m, power[1], &high1);
    uni_ryu_mul128(m, power[0], &high0);
    uni_u64 sum = high0 + low1;
    if (sum < high0) ++high1;
    return (high1 << (128 - shift)) | (sum >> (shift - 64));
}
static uni_u64 uni_ryu_mul_shift32(uni_u64 m, uni_u64 factor, int shift) {
    uni_u64 low = m * (factor & 0xffffffffu), high = m * (factor >> 32);
    return ((low >> 32) + high) >> (shift - 32);
}
static int uni_ryu_integer(char *out, uni_u64 value) {
    char reversed[24]; int count = 0, at = 0;
    do { reversed[count++] = (char)('0' + value % 10); value /= 10; } while (value);
    while (count) out[at++] = reversed[--count];
    return at;
}
static uni_u64 uni_ryu_shortest(uni_u64 vr, uni_u64 vp, uni_u64 vm, int accept_bounds, int vm_zeros, int vr_zeros,
                                int last_removed, int *removed) {
    *removed = 0;
    if (vm_zeros || vr_zeros) {
        while (vp / 10 > vm / 10) {
            vm_zeros = vm_zeros && vm % 10 == 0;
            vr_zeros = vr_zeros && last_removed == 0;
            last_removed = (int)(vr % 10);
            vr /= 10; vp /= 10; vm /= 10; ++*removed;
        }
        if (vm_zeros) {
            while (vm % 10 == 0) {
                vr_zeros = vr_zeros && last_removed == 0;
                last_removed = (int)(vr % 10);
                vr /= 10; vp /= 10; vm /= 10; ++*removed;
            }
        }
        if (vr_zeros && last_removed == 5 && vr % 2 == 0) last_removed = 4;
        return vr + ((vr == vm && (!accept_bounds || !vm_zeros)) || last_removed >= 5);
    }
    while (vp / 10 > vm / 10) {
        last_removed = (int)(vr % 10);
        vr /= 10; vp /= 10; vm /= 10; ++*removed;
    }
    return vr + (vr == vm || last_removed >= 5);
}
static int uni_ryu_decimal(char *out, uni_u64 value, int exponent) {
    char digits[24]; int count = uni_ryu_integer(digits, value), at = 0, k = exponent + count;
    if (k > -4 && k <= 16) {
        if (k <= 0) {
            out[at++] = '0'; out[at++] = '.';
            for (int i = 0; i < -k; ++i) out[at++] = '0';
            for (int i = 0; i < count; ++i) out[at++] = digits[i];
        } else if (k >= count) {
            for (int i = 0; i < count; ++i) out[at++] = digits[i];
            for (int i = count; i < k; ++i) out[at++] = '0';
            out[at++] = '.'; out[at++] = '0';
        } else {
            for (int i = 0; i < count; ++i) { if (i == k) out[at++] = '.'; out[at++] = digits[i]; }
        }
        return at;
    }
    out[at++] = digits[0];
    if (count > 1) { out[at++] = '.'; for (int i = 1; i < count; ++i) out[at++] = digits[i]; }
    int e = k - 1;
    out[at++] = 'e'; out[at++] = e < 0 ? '-' : '+'; if (e < 0) e = -e;
    if (e >= 100) out[at++] = (char)('0' + e / 100);
    out[at++] = (char)('0' + e / 10 % 10); out[at++] = (char)('0' + e % 10);
    return at;
}
static int uni_ryu_f64_finite(char *out, uni_u64 m2, int e2, int narrow_low) {
    int e = e2 + 2;
    if (e >= -52 && e <= 0 && (m2 & ((1ull << -e) - 1)) == 0) {
        int at = uni_ryu_integer(out, m2 >> -e);
        out[at++] = '.'; out[at++] = '0';
        return at;
    }
    int even = (m2 & 1) == 0, mm_shift = narrow_low ? 1 : 0, vm_zeros = 0, vr_zeros = 0, e10, removed;
    uni_u64 mv = 4 * m2, vr, vp, vm;
    if (e2 >= 0) {
        int q = uni_ryu_log10_pow2(e2) - (e2 > 3);
        int i = -e2 + q + 125 + uni_ryu_pow5_bits(q) - 1;
        e10 = q;
        vr = uni_ryu_mul_shift64(mv, UNI_POW5_INVERSE[q], i);
        vp = uni_ryu_mul_shift64(mv + 2, UNI_POW5_INVERSE[q], i);
        vm = uni_ryu_mul_shift64(mv - 1 - mm_shift, UNI_POW5_INVERSE[q], i);
        if (q <= 21) {
            if (mv % 5 == 0) vr_zeros = uni_ryu_pow5_factor(mv) >= q;
            else if (even) vm_zeros = uni_ryu_pow5_factor(mv - 1 - mm_shift) >= q;
            else if (uni_ryu_pow5_factor(mv + 2) >= q) vp -= 1;
        }
    } else {
        int q = uni_ryu_log10_pow5(-e2) - (-e2 > 1);
        int i = -e2 - q, j = q - (uni_ryu_pow5_bits(i) - 125);
        e10 = q + e2;
        vr = uni_ryu_mul_shift64(mv, UNI_POW5_SPLIT[i], j);
        vp = uni_ryu_mul_shift64(mv + 2, UNI_POW5_SPLIT[i], j);
        vm = uni_ryu_mul_shift64(mv - 1 - mm_shift, UNI_POW5_SPLIT[i], j);
        if (q <= 1) {
            vr_zeros = 1;
            if (even) vm_zeros = mm_shift == 1; else vp -= 1;
        } else if (q < 63) vr_zeros = (mv & ((1ull << q) - 1)) == 0;
    }
    uni_u64 value = uni_ryu_shortest(vr, vp, vm, even, vm_zeros, vr_zeros, 0, &removed);
    return uni_ryu_decimal(out, value, e10 + removed);
}
static int uni_ryu_f32_finite(char *out, uni_u64 m2, int e2, int narrow_low) {
    int even = (m2 & 1) == 0, mm_shift = narrow_low ? 1 : 0, vm_zeros = 0, vr_zeros = 0, last_removed = 0, e10, removed;
    uni_u64 mv = 4 * m2, vr, vp, vm;
    if (e2 >= 0) {
        int q = uni_ryu_log10_pow2(e2);
        int i = -e2 + q + 61 + uni_ryu_pow5_bits(q) - 1;
        uni_u64 factor = UNI_POW5_INVERSE[q][1] + 1;
        e10 = q;
        vr = uni_ryu_mul_shift32(mv, factor, i);
        vp = uni_ryu_mul_shift32(mv + 2, factor, i);
        vm = uni_ryu_mul_shift32(mv - 1 - mm_shift, factor, i);
        if (q != 0 && (vp - 1) / 10 <= vm / 10) {
            int l = 61 + uni_ryu_pow5_bits(q - 1) - 1;
            last_removed = (int)(uni_ryu_mul_shift32(mv, UNI_POW5_INVERSE[q - 1][1] + 1, -e2 + q - 1 + l) % 10);
        }
        if (q <= 9) {
            if (mv % 5 == 0) vr_zeros = uni_ryu_pow5_factor(mv) >= q;
            else if (even) vm_zeros = uni_ryu_pow5_factor(mv - 1 - mm_shift) >= q;
            else if (uni_ryu_pow5_factor(mv + 2) >= q) vp -= 1;
        }
    } else {
        int q = uni_ryu_log10_pow5(-e2);
        int i = -e2 - q, j = q - (uni_ryu_pow5_bits(i) - 61);
        uni_u64 factor = UNI_POW5_SPLIT[i][1];
        e10 = q + e2;
        vr = uni_ryu_mul_shift32(mv, factor, j);
        vp = uni_ryu_mul_shift32(mv + 2, factor, j);
        vm = uni_ryu_mul_shift32(mv - 1 - mm_shift, factor, j);
        if (q != 0 && (vp - 1) / 10 <= vm / 10) {
            int j1 = q - 1 - (uni_ryu_pow5_bits(i + 1) - 61);
            last_removed = (int)(uni_ryu_mul_shift32(mv, UNI_POW5_SPLIT[i + 1][1], j1) % 10);
        }
        if (q <= 1) {
            vr_zeros = 1;
            if (even) vm_zeros = mm_shift == 1; else vp -= 1;
        } else if (q < 31) vr_zeros = (mv & ((1ull << (q - 1)) - 1)) == 0;
    }
    uni_u64 value = uni_ryu_shortest(vr, vp, vm, even, vm_zeros, vr_zeros, last_removed, &removed);
    return uni_ryu_decimal(out, value, e10 + removed);
}
/* uni_format_float writes at most 32 bytes: the text core/format_float writes for an f32 (precision 32) or f64. */
static int uni_format_float(char *out, double value, int precision) {
    int at = 0, negative, biased, f32 = precision == 32;
    uni_u64 mantissa;
    if (f32) {
        float narrow = (float)value; uni_u32 bits; __builtin_memcpy(&bits, &narrow, 4);
        negative = (int)(bits >> 31); biased = (int)((bits >> 23) & 255); mantissa = bits & 8388607u;
    } else {
        uni_u64 bits; __builtin_memcpy(&bits, &value, 8);
        negative = (int)(bits >> 63); biased = (int)((bits >> 52) & 2047); mantissa = bits & 4503599627370495ull;
    }
    if (biased == (f32 ? 255 : 2047)) {
        if (mantissa) { out[0] = 'n'; out[1] = 'a'; out[2] = 'n'; return 3; }
        if (negative) out[at++] = '-';
        out[at++] = 'i'; out[at++] = 'n'; out[at++] = 'f';
        return at;
    }
    if (negative) out[at++] = '-';
    if (!biased && !mantissa) { out[at++] = '0'; out[at++] = '.'; out[at++] = '0'; return at; }
    if (f32) {
        if (!biased) return at + uni_ryu_f32_finite(out + at, mantissa, -151, 1);
        return at + uni_ryu_f32_finite(out + at, mantissa + 8388608u, biased - 152, mantissa != 0 || biased <= 1);
    }
    if (!biased) return at + uni_ryu_f64_finite(out + at, mantissa, -1076, 1);
    return at + uni_ryu_f64_finite(out + at, mantissa + 4503599627370496ull, biased - 1077, mantissa != 0 || biased <= 1);
}
