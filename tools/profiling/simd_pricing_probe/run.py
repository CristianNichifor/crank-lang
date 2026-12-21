#!/usr/bin/env python3
"""Compare static SIMD inventories and run isolated candidate instruction counts.

Run from any directory with Python, Clang, LLD, llvm-objdump and Node available.
The candidate table is review data only. Production pricing is never modified.
In outputs/simd-pricing-probe, candidate-counts.json records exact dynamic
counts on the all-opcode loop, alternating division branches, Direct Wasm
operation matrix and hosted Crank checksums. Matrix and checksum rows show
per-opcode executions and the SIMD share of raw and weighted counts. Every
matrix round must execute each emitted SIMD instruction once in both debug
and release. --include-narrow adds the isolated Clang vector experiment.
Only compiler inventories contribute to coverage.json. Use --require-complete
to reject candidate rows unseen on the current toolchain. price-decisions.tsv
shows pending prices and the effect of changing one price at a time.
"""
import argparse
import csv
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))
from tools.profiling import wasm_instruction_profile as profile
from tools.profiling.simd_pricing_probe import audit, dynamic


def run(*args):
    completed = subprocess.run(args, capture_output=True, text=True)
    if completed.returncode:
        sys.stderr.write(completed.stderr)
        completed.check_returncode()
    return completed.stdout


# Proposed division prices retain the existing scalar model's lane cost.
# All other rows in this particular review table have an explicit unit price.
DIVISION_LANES = {0xe7: (0x95, 4), 0xf3: (0xa3, 2)}


def candidate_prices(path=HERE / 'candidate-prices.tsv'):
    prices, mnemonics = {}, set()
    with path.open(newline='') as source:
        rows = csv.DictReader(source, delimiter='\t')
        if rows.fieldnames != ['subopcode', 'mnemonic', 'class', 'weight']:
            raise ValueError(f'Invalid candidate table header: {path}')
        for row in rows:
            if None in row or not all(row.values()):
                raise ValueError(f'Incomplete candidate row: {row}')
            subopcode = int(row['subopcode'], 16)
            weight = int(row['weight'])
            mnemonic, op_class = row['mnemonic'], row['class']
            if not 0 <= subopcode <= 0xff or subopcode in prices or mnemonic in mnemonics:
                raise ValueError(f'Invalid or duplicate candidate: {row}')
            # Zero immediates suffice to validate which standard subopcodes
            # are admitted by the same decoder used in the count gate.
            profile.decode_simd(profile.Reader(profile.uleb(subopcode) + bytes(16)))
            if op_class != profile._simd_class(subopcode):
                raise ValueError(f'Invalid candidate class: {row}')
            expected = 1
            if subopcode in DIVISION_LANES:
                scalar, lanes = DIVISION_LANES[subopcode]
                expected = profile.OP_WEIGHTS[scalar] * lanes
            if weight != expected:
                raise ValueError(f'Candidate disagrees with proposed price policy: {row}')
            prices[subopcode] = (mnemonic, op_class, weight)
            mnemonics.add(mnemonic)
    if not prices:
        raise ValueError(f'Empty candidate table: {path}')
    return prices


def coverage(reports, prices):
    """Return missing emitted rows and candidates not observed in these builds."""
    observed = {int(opcode.split()[0], 16): opcode
                for report in reports.values() for opcode in report['opcodes']}
    missing = [observed[subopcode] for subopcode in sorted(observed.keys() - prices.keys())]
    unobserved = [f'{subopcode:#04x} {prices[subopcode][0]}'
                  for subopcode in sorted(prices.keys() - observed.keys())]
    return missing, unobserved


def write_decisions(path, prices, evidence, counts):
    """Summarize measured price sensitivities separately for each workload."""
    samples = {
        'candidate_loop_257': ('candidate-loop', 257),
        'direct_matrix_17': ('direct-on', 17),
        'clang_ambient_65': ('release-on', 65),
        'hosted_direct_checksum_257': ('hosted-release-direct-vector', 257),
    }
    if 'clang-vector.wasm' in counts:
        samples['narrow_clang_experiment_257'] = ('clang-vector.wasm', 257)
    with path.open('w', newline='') as output:
        writer = csv.writer(output, delimiter='\t', lineterminator='\n')
        writer.writerow(['subopcode', 'mnemonic', 'class', 'production', 'decision', 'candidate_units',
                         'derivation', 'compiler_builds', 'loop_delta_if_unit',
                         *(f'{name}_delta_plus_one' for name in samples)])
        for opcode, (name, op_class, weight) in sorted(prices.items()):
            label = f'{opcode:#04x} {name}'
            basis = 'one ordinary guest instruction'
            if opcode in DIVISION_LANES:
                scalar, lanes = DIVISION_LANES[opcode]
                basis = f'{lanes} lanes x scalar {scalar:#04x} at {profile.OP_WEIGHTS[scalar]} units'
            deltas = []
            for build, rounds in samples.values():
                row, = (row for row in counts[build] if row['rounds'] == rounds)
                deltas.append(row['simd_executions'].get(label, 0))
            writer.writerow([f'{opcode:#04x}', name, op_class, 'unpriced', 'pending review', weight,
                             basis, ','.join(evidence[label]), (1 - weight) * deltas[0], *deltas])


def binary_counts(binary):
    names = profile.function_names(binary)
    return {names[index]: counts for index, counts in body_counts(binary)}


def body_counts(binary):
    """Yield instruction counts by function index, including modules without names."""
    sections = dict(profile.sections(binary))
    imported, _ = profile._imports(sections.get(2, b'\x00'))
    reader = profile.Reader(sections[10])
    for index in range(reader.leb()):
        body = profile.Reader(reader.take(reader.leb()))
        for _ in range(body.leb()):
            body.leb()
            body.byte()
        counts = Counter()
        while body.position < body.end:
            if body.data[body.position] == 0xfd:
                body.byte()
                counts[profile.decode_simd(body)] += 1
            else:
                profile._instruction(body, -1)
        yield len(imported) + index, counts


def llvm_counts(disassembly, *, by_index=False):
    index = 0
    functions, mnemonics, current = {}, {}, None
    for line in disassembly.splitlines():
        header = re.match(r'^\w+ <([^>]*)>:', line)
        if header:
            # Release builds can lack function names. Use code order for
            # import-free modules, with or without a debug name section.
            if by_index and header[1] != 'CODE':
                current = f'function_{index}'
                index += 1
            else:
                current = header[1]
            continue
        instruction = re.match(r'^\s*[0-9a-f]+:\s+((?:[0-9a-f]{2}\s+)+)\s*([\w.]+)', line)
        if instruction is None:
            continue
        raw = bytes.fromhex(instruction[1])
        if raw[0] != 0xfd:
            continue
        reader = profile.Reader(raw, 1)
        subopcode = profile.decode_simd(reader)
        if reader.position != len(raw):
            raise ValueError(f'Decoder disagrees with LLVM instruction boundary: {line}')
        mnemonic = instruction[2]
        if subopcode in mnemonics and mnemonics[subopcode] != mnemonic:
            raise ValueError(f'Conflicting LLVM mnemonics: {line}')
        mnemonics[subopcode] = mnemonic
        functions.setdefault(current, Counter())[subopcode] += 1
    return functions, mnemonics


def _lane_case(lane):
    bits = int(lane[1:])
    count = 128 // bits
    carrier = f'u{bits}'
    floating = lane.startswith('f')
    first = f'{lane}_from_bits(x)' if floating else 'x'
    last = f'{lane}_from_bits(y)' if floating else 'y'
    extracted = f'simd.extract(b, {count - 1})'
    if floating:
        extracted = f'{lane}_to_bits({extracted})'
    return f"""
export extern "C" fn compare_{lane}(x: {carrier}, y: {carrier}) -> i32 {{
    let a = simd.splat({lane}, {count}, {first})
    let b = simd.replace(a, {count - 1}, {last})
    if {extracted} != y {{ return 2 }}
    if a == b {{ return 1 }}
    return 0
}}
"""


def _matrix_driver():
    """Execute every operation in the inventory once per loop iteration."""
    body = []
    for bits in (8, 16, 32, 64):
        count = 128 // bits
        for lane in (f'i{bits}', f'u{bits}'):
            body.append(f"""
        let a_{lane} = [{count}]{lane} {{ repeat 3 }}
        mut out_{lane} = [{count}]{lane} {{ repeat 0 }}
        add_{lane}(view(a_{lane}), view(a_{lane}), mut out_{lane})
        if out_{lane}[{count - 1}] != 6 {{ return 0 }}""")
    for lane in ('u8', 'u16', 'u32', 'u64', 'f32', 'f64'):
        body.append(f"""
        if compare_{lane}(0, 1) != 0 {{ return 0 }}""")
    return """
export extern "C" fn verify(rounds: u64) -> u64 {
    mut completed: u64 = 0
    for i in 0 as u64..rounds {""" + ''.join(body) + """
        if extract_i8(-128) != -128 { return 0 }
        if extract_i16(-32768) != -32768 { return 0 }
        if extract_f32(2147483648) != 2147483648 { return 0 }
        if extract_f64(9223372036854775808) != 9223372036854775808 { return 0 }
        completed += 1
    }
    return completed
}
"""


def check_direct_inventory(report):
    """Check instructions per source operation independently of the emitter tables."""
    # Eight integer shapes, each with two from_array, one to_array and one
    # wrapping_add. Four signed/float splat and extract pairs. Six comparison
    # functions each have one splat, replacement, extract and whole equality.
    expected = Counter({0x00: 8 * 5 + 4 + 6 * 4, 0x0b: 8 * 4 + 4 + 6 * 2,
                        0x53: 6, 0x6e: 2, 0x8e: 2, 0xae: 2, 0xce: 2})
    expected.update((0x0f, 0x15, 0x10, 0x18, 0x13, 0x1f, 0x14, 0x21))
    expected.update(range(0x0f, 0x15))  # splats
    expected.update((0x17, 0x1a, 0x1c, 0x1e, 0x20, 0x22))  # replacements
    expected.update((0x16, 0x19, 0x1b, 0x1d, 0x1f, 0x21))  # extracts
    expected.update((0x24, 0x2e, 0x38, 0xd7, 0x42, 0x48))  # mismatch masks
    actual = Counter({int(key.split()[0], 16): row['explicit']
                      for key, row in report['opcodes'].items()})
    if actual != expected:
        raise ValueError(f'Direct SIMD inventory changed: missing {expected - actual}, extra {actual - expected}')


def direct_inventory(path, enabled, prices, *, debug=False):
    """Build and disassemble the Direct Wasm integer and float operation matrix."""
    from crank_lang.backends.direct_wasm.direct_wasm import build
    from crank_lang.frontend.modules import compile_path

    fixture = ROOT / 'tools/checks/simd_native_probe/integer.crk'
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / 'integer.crk'
        source.write_text(fixture.read_text() + """
export extern "C" fn extract_i8(x: i8) -> i8 {
    return simd.extract(simd.splat(i8, 16, x), 15)
}

export extern "C" fn extract_i16(x: i16) -> i16 {
    return simd.extract(simd.splat(i16, 8, x), 7)
}

export extern "C" fn extract_f32(x: u32) -> u32 {
    return f32_to_bits(simd.extract(simd.splat(f32, 4, f32_from_bits(x)), 3))
}

export extern "C" fn extract_f64(x: u64) -> u64 {
    return f64_to_bits(simd.extract(simd.splat(f64, 2, f64_from_bits(x)), 1))
}
""" + ''.join(_lane_case(lane) for lane in ('u8', 'u16', 'u32', 'u64', 'f32', 'f64')) + _matrix_driver())
        _, checker, diagnostics, _ = compile_path(source)
        if diagnostics:
            raise RuntimeError(diagnostics)
        build(checker, folder, experimental_simd=enabled, experimental_float_v128=enabled,
              line_table=debug, trap_reports=debug)
        path.write_bytes((Path(folder) / 'module.wasm').read_bytes())
    report = inventory(path, enabled, prices, by_index=True)
    if enabled:
        check_direct_inventory(report)
    return report


def inventory(path, enabled, prices, *, by_index=False):
    disassembly = run('llvm-objdump', '-d', str(path))
    path.with_suffix('.disassembly.txt').write_text(disassembly)
    binary = path.read_bytes()
    if by_index:
        # The Direct fixture is import-free, so code order equals function index.
        functions = {f'function_{index}': counts for index, counts in body_counts(binary)}
    else:
        functions = binary_counts(binary)
    llvm, mnemonics = llvm_counts(disassembly, by_index=by_index)
    if {name: counts for name, counts in functions.items() if counts} != llvm:
        raise ValueError(f'Decoder and LLVM inventories disagree: {path}')
    return report_inventory(path, binary, functions, mnemonics, enabled, prices)


def report_inventory(path, binary, functions, mnemonics, enabled, prices):
    explicit, ambient = Counter(), Counter()
    for name, counts in functions.items():
        (ambient if name.startswith('ambient_') else explicit).update(counts)
    combined = explicit + ambient
    if bool(combined) != enabled or (enabled and not explicit):
        raise ValueError(f'Unexpected SIMD emission: {path}')
    # Test the real enforcement path without installing any candidate weights.
    try:
        profile.instrument(binary, simd_model=None)
    except ValueError as error:
        if not combined or 'Unpriced SIMD instruction' not in str(error):
            raise
        enforcement = str(error)
    else:
        if combined:
            raise ValueError(f'SIMD accepted without approved pricing: {path}')
        enforcement = 'accepted (scalar-only)'
    rows = {}
    for subopcode in sorted(combined):
        mnemonic = mnemonics[subopcode]
        op_class = profile._simd_class(subopcode)
        candidate = prices.get(subopcode)
        if candidate is not None and candidate[:2] != (mnemonic, op_class):
            raise ValueError(f'Candidate mnemonic/class disagrees with inventory: {subopcode:#x}')
        rows[f'{subopcode:#04x} {mnemonic}'] = {
            'class': op_class,
            'explicit': explicit[subopcode],
            'ambient': ambient[subopcode],
            'candidate_weight': candidate[2] if candidate else None,
            'functions': {name: counts[subopcode] for name, counts in functions.items()
                          if counts[subopcode]},
        }
    static_cost = (sum(row['candidate_weight'] * (row['explicit'] + row['ambient'])
                       for row in rows.values())
                   if all(row['candidate_weight'] is not None for row in rows.values()) else None)
    return {'enforcement': enforcement, 'functions': len(functions),
            'distinct_opcodes': len(combined), 'static_occurrences': sum(combined.values()),
            'candidate_simd_static_cost': static_cost, 'opcodes': rows}


def hosted_checksums(output, prices, review):
    """Measure untouched Crank build artifacts, including debug custom sections."""
    from crank_lang.backends.c.backend import build as clang_build
    from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
    from crank_lang.frontend.modules import compile_path

    _, checker, diagnostics, _ = compile_path(ROOT / 'benchmarks/simd-checksum/narrow.crk')
    if diagnostics:
        raise ValueError(diagnostics)
    reports, counts, modules = {}, {}, []
    for mode in ('debug', 'release'):
        debug = mode == 'debug'
        for variant in ('clang', 'direct', 'direct-vector'):
            name = f'hosted-{mode}-{variant}'
            folder = output / name
            enabled = variant == 'direct-vector'
            if variant == 'clang':
                clang_build(checker, folder, target='wasm', optimize=not debug, build_facts=True)
            else:
                direct_build(checker, folder, experimental_simd=enabled, trap_reports=debug,
                             line_table=debug, build_facts=True)
            path = folder / 'module.wasm'
            binary = path.read_bytes()
            reports[name] = inventory(path, enabled, prices, by_index=True)
            if enabled and '0x8e i16x8.add' not in reports[name]['opcodes']:
                raise ValueError(f'No vector addition in {name}')
            counts[name] = dynamic.measure_checksum(review, binary, reports[name], prices)
            modules.append(str(path))

    # Instrumentation strips custom sections. Load the original binaries too.
    run('node', '-e', """
        const assert = require('node:assert/strict');
        for (const path of process.argv.slice(1)) {
            const module = new WebAssembly.Module(require('node:fs').readFileSync(path));
            const guest = new WebAssembly.Instance(module).exports;
            assert.equal(guest.verify(257n), 1107572n, path);
        }
    """, *modules)
    return reports, counts


def clang_probe(path, enabled, optimization, prices, review):
    common = ['--target=wasm32', '-std=c11', '-ffp-contract=off', '-fno-fast-math',
              '-Wall', '-Werror', '-ffreestanding', '-fno-builtin', '-nostdlib',
              '-Wl,--no-entry', '-Wl,--export-memory']
    simd = ['-msimd128'] if enabled else []
    run('clang', *common, *optimization, *simd, str(HERE / 'probe.c'), '-o', str(path))
    report = inventory(path, enabled, prices)
    return report, dynamic.measure_ambient(review, path.read_bytes(), report, prices)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--include-narrow', action='store_true',
                        help='also run the Linux narrow checksum and include its Wasm inventories')
    parser.add_argument('--require-complete', action='store_true',
                        help='fail if any candidate lacks compiler emission evidence')
    args = parser.parse_args()
    output = ROOT / 'outputs' / 'simd-pricing-probe'
    output.mkdir(parents=True, exist_ok=True)
    versions = '\n'.join(run(command, '--version') for command in
                         ('clang', 'wasm-ld', 'llvm-objdump', 'node'))
    (output / 'tool-versions.txt').write_text(versions)
    debug = ['-O0', '-g']
    release = ['-O2', '-gline-tables-only']
    builds = {
        'debug-off': (False, debug),
        'debug-on': (True, debug),
        'release-off': (False, release),
        'release-on': (True, release),
        'release-on-no-autovec': (True, release + ['-fno-vectorize', '-fno-slp-vectorize']),
    }
    prices = candidate_prices()
    review = dynamic.candidate_profiler(prices)
    audit.check_candidates(prices, review)
    reports, binaries, counts = {}, [], {}
    for name, (enabled, optimization) in builds.items():
        path = output / f'{name}.wasm'
        reports[name], counts[name] = clang_probe(path, enabled, optimization, prices, review)
        binaries.append(str(path))
    direct = []
    for debug in (False, True):
        for enabled in (False, True):
            name = ('direct-debug-' if debug else 'direct-') + ('on' if enabled else 'off')
            path = output / f'{name}.wasm'
            reports[name] = direct_inventory(path, enabled, prices, debug=debug)
            counts[name] = dynamic.measure_matrix(review, path.read_bytes(), reports[name], prices)
            direct.append(str(path))
    smoke = run('node', str(HERE / 'smoke.mjs'), *binaries)
    smoke += run('node', str(HERE / 'direct-smoke.mjs'), *direct)
    loop = dynamic.loop_module()
    loop_path = output / 'candidate-loop.wasm'
    loop_path.write_bytes(loop)
    # Disassemble every candidate even when this compiler never emits it.
    # This synthetic inventory must never satisfy --require-complete.
    loop_inventory = inventory(loop_path, True, prices, by_index=True)
    counts['candidate-loop'] = dynamic.measure_loop(review, loop, loop_inventory, prices)
    divisions = dynamic.division_module()
    (output / 'candidate-divisions.wasm').write_bytes(divisions)
    counts['candidate-divisions'] = dynamic.measure_divisions(review, divisions)
    hosted_reports, hosted_counts = hosted_checksums(output, prices, review)
    reports.update(hosted_reports)
    counts.update(hosted_counts)
    if args.include_narrow:
        # Always rebuild with this checkout and toolchain. Never count stale
        # observations from a previous checksum run as opcode coverage.
        smoke += run(sys.executable, str(ROOT / 'benchmarks/simd-checksum/check_narrow.py'))
        narrow = ROOT / 'outputs/simd-checksum/narrow/report.json'
        for name, report in json.loads(narrow.read_text())['wasm'].items():
            reports['narrow/' + name] = report
            binary = (narrow.parent / name).read_bytes()
            counts[name] = dynamic.measure_checksum(review, binary, report, prices)
    (output / 'candidate-counts.json').write_text(json.dumps(counts, indent=2) + '\n')
    (output / 'smoke.log').write_text(smoke)
    (output / 'observations.json').write_text(json.dumps(reports, indent=2) + '\n')
    missing, unobserved = coverage(reports, prices)
    # A C intrinsics probe can otherwise mask missing Crank lowering. Keep
    # every observed build visible alongside the aggregate coverage result.
    evidence = {f'{op:#04x} {name}': [build for build, report in reports.items()
                                     if f'{op:#04x} {name}' in report['opcodes']]
                for op, (name, _, _) in sorted(prices.items())}
    (output / 'coverage.json').write_text(json.dumps({
        'candidate_rows': len(prices), 'missing': missing, 'unobserved': unobserved,
        'observed_in': evidence,
    }, indent=2) + '\n')
    write_decisions(output / 'price-decisions.tsv', prices, evidence, counts)
    if missing:
        raise SystemExit('Emitted opcodes missing candidate prices: ' + ', '.join(missing))
    if unobserved:
        message = 'Candidate rows unobserved with these tools: ' + ', '.join(unobserved)
        if args.require_complete:
            raise SystemExit(message)
        print(message)
    print(f'Probe passed. Reports: {output}')


if __name__ == '__main__':
    main()
