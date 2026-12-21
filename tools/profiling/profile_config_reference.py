"""Generate isolated native C diagnostics from the benchmark reference."""

from pathlib import Path
import re

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench.benchmark_config import command, sha
from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'benchmarks/config/main.c'
DUPLICATE_SCAN = '''        for (size_t i = 0; i < items->len; ++i) {
            if (equal_field(data, section, items->data[i].section) &&
                equal_field(data, line.name, items->data[i].key)) {
                *diagnostic = (struct diagnostic){"duplicate-key", line.name};
                return NULL;
            }
        }
'''
COPY_AND_GROW = '''        if (!copy_field(&item.section, data, section) ||
            !copy_field(&item.key, data, line.name) ||
            !decode_field(&item.value, data, line) ||
            (items->len == items->capacity && !grow_entries(items))) {
            release_entry(item);
            return "allocation failed";
        }'''
COUNTERS = (
    'allocation_requests', 'allocation_successes',
    'allocation_requested_bytes', 'allocation_successful_bytes', 'frees',
    'reallocation_requests', 'reallocation_successes',
    'reallocation_requested_bytes', 'reallocation_successful_bytes',
    'input_growth_copied_bytes', 'memcpy_requested_bytes',
    'entry_growth_copied_bytes', 'decoded_value_bytes',
    'prior_entry_visits', 'key_comparisons',
)
PHASES = ('input', 'utf8', 'duplicates', 'fields', 'growth')


def replace(source, old, new):
    count = source.count(old)
    if count != 1:
        raise ValueError(f'C reference instrumentation expected one occurrence of {old!r}, found {count}')
    return source.replace(old, new)


def replace_calls(source, function, count):
    source, found = re.subn(rf'\b{function}(?=\s*\()', f'profile_{function}', source)
    if found != count:
        raise ValueError(f'C reference instrumentation expected {count} calls to {function}, found {found}')
    return source


def stderr_record(mode):
    group = 'counters' if mode == 'counters' else 'phase_ns'
    keys = COUNTERS if mode == 'counters' else PHASES
    fields = ','.join(rf'\"{name}\":%" PRIu64 "' for name in keys)
    counters, phases = (fields, '') if mode == 'counters' else ('', fields)
    args = ',\n            '.join(f'{group}.{name}' for name in keys)
    return rf'''
static void profile_report(void) {{
    fprintf(stderr, "{{\"backend\":\"c\",\"mode\":\"{mode}\","
            "\"counters\":{{{counters}}},\"phase_ns\":{{{phases}}}}}\n",
            {args});
}}
'''


def with_probe(source, mode, probe, preamble=''):
    group = 'counters' if mode == 'counters' else 'phase_ns'
    keys = COUNTERS if mode == 'counters' else PHASES
    members = '\n'.join(f'    uint64_t {name};' for name in keys)
    declarations = f'static struct {{\n{members}\n}} {group};\n'
    anchor = '#define BYTE_LIMIT (64u * 1024u * 1024u)'
    source = replace(source, anchor, '\n'.join((declarations, probe, stderr_record(mode), anchor)))
    output = '    if (written < 0 || fflush(stdout) == EOF) {'
    return preamble + replace(source, output, f'    profile_report();\n{output}')


def add_counters(source):
    for function, count in (('malloc', 3), ('realloc', 1), ('free', 6), ('memcpy', 2)):
        source = replace_calls(source, function, count)
    scan = DUPLICATE_SCAN.replace(
        '            if (equal_field',
        '            ++counters.prior_entry_visits;\n            if (equal_field',
    ).replace(
        '                equal_field(data, line.name, items->data[i].key)) {',
        '                (++counters.key_comparisons, equal_field(data, line.name, items->data[i].key))) {',
    )
    source = replace(source, DUPLICATE_SCAN, scan)
    copy = '    if (items->len) profile_memcpy(fresh, items->data, items->len * sizeof(*fresh));'
    source = replace(source, copy, '    counters.entry_growth_copied_bytes += items->len * sizeof(*fresh);\n' + copy)
    write = '        field->data[j++] ='
    source = replace(source, write, '        ++counters.decoded_value_bytes;\n' + write)
    return with_probe(source, 'counters', '''static void *profile_malloc(size_t size) {
    ++counters.allocation_requests;
    counters.allocation_requested_bytes += size;
    void *result = malloc(size);
    if (result) {
        ++counters.allocation_successes;
        counters.allocation_successful_bytes += size;
    }
    return result;
}

static void *profile_realloc(void *ptr, size_t size) {
    ++counters.reallocation_requests;
    counters.reallocation_requested_bytes += size;
    void *result = realloc(ptr, size);
    if (result) {
        ++counters.reallocation_successes;
        counters.reallocation_successful_bytes += size;
    }
    return result;
}

static void profile_free(void *ptr) {
    if (ptr) ++counters.frees;
    free(ptr);
}

static void profile_memcpy(void *dest, const void *src, size_t len) {
    counters.memcpy_requested_bytes += len;
    memcpy(dest, src, len);
}''')


def add_phases(source):
    source = replace(source, '    const char *error = read_input(&input);', '''    uint64_t input_start = profile_now();
    const char *error = read_input(&input);
    phase_ns.input += profile_now() - input_start;''')
    source = replace(source, '    if (!valid_utf8(data, input.len)) {', '''    uint64_t utf8_start = profile_now();
    bool utf8_ok = valid_utf8(data, input.len);
    phase_ns.utf8 += profile_now() - utf8_start;
    if (!utf8_ok) {''')
    scan = DUPLICATE_SCAN.replace(
        '                *diagnostic',
        '                phase_ns.duplicates += profile_now() - duplicate_start;\n                *diagnostic',
    )
    source = replace(source, DUPLICATE_SCAN, '        uint64_t duplicate_start = profile_now();\n' + scan
                     + '        phase_ns.duplicates += profile_now() - duplicate_start;\n')
    source = replace(source, COPY_AND_GROW, '''        uint64_t field_start = profile_now();
        bool fields_ok = copy_field(&item.section, data, section) &&
            copy_field(&item.key, data, line.name) &&
            decode_field(&item.value, data, line);
        phase_ns.fields += profile_now() - field_start;
        bool growth_ok = true;
        if (fields_ok && items->len == items->capacity) {
            uint64_t growth_start = profile_now();
            growth_ok = grow_entries(items);
            phase_ns.growth += profile_now() - growth_start;
        }
        if (!fields_ok || !growth_ok) {
            release_entry(item);
            return "allocation failed";
        }''')
    return with_probe(source, 'phases', '''static uint64_t profile_now(void) {
#ifdef _WIN32
    LARGE_INTEGER ticks, rate;
    if (!QueryPerformanceCounter(&ticks) || !QueryPerformanceFrequency(&rate) || rate.QuadPart <= 0) abort();
    uint64_t count = (uint64_t)ticks.QuadPart, hz = (uint64_t)rate.QuadPart;
    return (count / hz) * UINT64_C(1000000000) + (count % hz) * UINT64_C(1000000000) / hz;
#else
    struct timespec stamp;
    if (clock_gettime(CLOCK_MONOTONIC, &stamp) != 0) abort();
    return (uint64_t)stamp.tv_sec * UINT64_C(1000000000) + (uint64_t)stamp.tv_nsec;
#endif
}''', '#ifdef _WIN32\n#include <windows.h>\n#else\n#define _POSIX_C_SOURCE 200809L\n#include <time.h>\n#endif\n')


def prepare(dest: Path, tools: dict) -> dict:
    """Build the four copies and return their executable paths and provenance."""
    dest = dest.resolve()
    original = SOURCE.read_bytes()
    source = original.decode('utf-8').replace('\r\n', '\n')
    if sys.platform == 'win32':
        # The reference parses byte spans, so avoid CRT newline and EOF translation.
        source = '#include <io.h>\n#include <fcntl.h>\n' + replace(source, 'int main(void) {', '''int main(void) {
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0) return 1;''')
    unique = replace(source, DUPLICATE_SCAN, '')
    # With its only callers removed, Clang diagnoses the unused helper under -Werror.
    unique = replace(unique, '''static bool equal_field(const uint8_t *data, struct span span, struct bytes owned) {
    return span.end - span.start == owned.len &&
        (!owned.len || memcmp(data + span.start, owned.data, owned.len) == 0);
}

''', '')
    variants = {'baseline': source, 'no_duplicates': unique,
                'counters': add_counters(source), 'phases': add_phases(source)}
    manifest = {
        'executables': {},
        'commands': {},
        'sources': {str(SOURCE.relative_to(ROOT)): sha(original)},
        'notes': [
            'No-duplicates skips the duplicate scan for known-unique workload diagnostics. It accepts duplicate keys.',
            'Allocation counters cover explicit malloc, including entry storage and fields. Reallocation counters '
            'cover stdin buffer requests (including its initial allocation) and record requested capacities.',
            'Frees counts explicit free calls with non-null pointers. Realloc may internally resize, move or '
            'release allocation storage. Those libc operations are unobserved, and there is no explicit C '
            'input-growth copy to count.',
            'Memcpy bytes count requested source-level copies of fields and entry storage. Decoded value bytes '
            'count writes in the value-decoding loop separately.',
            'Monotonic phase intervals are disjoint and include callees. Input includes reading and realloc. '
            'Growth is entry storage only. Line scanning, bookkeeping, summary and cleanup are outside these scopes.',
        ],
    }
    for mode, variant in variants.items():
        directory = dest / mode
        directory.mkdir(parents=True, exist_ok=True)
        path, executable = directory / 'main.c', directory / host_target().program_name
        data = variant.encode('utf-8')
        path.write_bytes(data)
        args = [tools['clang'], '-std=c11', '-O3', '-g', '-Wall', '-Wextra', '-Werror',
                str(path), *host_target().link_options(), '-o', str(executable)]
        command(args)
        manifest['executables'][mode] = str(executable)
        manifest['commands'][mode] = args
        manifest['sources'][f'{mode}/main.c'] = sha(data)
    return manifest
