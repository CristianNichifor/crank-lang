"""Independent boundary and rejection checks for the private pricing table."""
import json
import subprocess

from crank_lang.backends.direct_wasm.wasm_binary import Module, OP, uleb
from tools.profiling import wasm_instruction_profile as profile


def _immediates(mnemonic):
    """Build legal and malformed operands from the spelling, independently of the decoder."""
    alignments = {'v128.load': 4, 'v128.store': 4, 'v128.load8_splat': 0,
                  'v128.load16_splat': 1, 'v128.load32_splat': 2, 'v128.load64_splat': 3}
    if mnemonic in alignments:
        alignment = alignments[mnemonic]
        # A multi-byte offset makes consuming only the alignment detectable.
        return bytes([alignment]) + uleb(253), (bytes([alignment + 1, 0]), 'alignment flags')
    if mnemonic == 'v128.const':
        return b'\xfd' * 16, None  # arbitrary bits, including apparent opcode prefixes
    if mnemonic == 'i8x16.shuffle':
        return bytes(range(16, 32)), (bytes(15) + b'\x20', 'shuffle index')
    if '_lane' in mnemonic:
        lanes = int(mnemonic.partition('.')[0].split('x')[1])
        return bytes([lanes - 1]), (bytes([lanes]), 'lane index')
    return b'', None


def _isolated(instruction):
    # A polymorphic stack supplies operands even for v128.store. No earlier
    # SIMD instruction can trigger the rejection in place of the target.
    module = Module()
    module.declare_memory(1)
    function = module.declare_function((), None)
    module.define_function(function, (), OP['unreachable'] + instruction + OP['unreachable'])
    return module.encode()


def _reject(binary, diagnostic, label, *, exact=False):
    try:
        profile.instrument(binary, simd_model=None)
    except ValueError as error:
        if str(error) == diagnostic or (not exact and diagnostic in str(error)):
            return
        raise ValueError(f'{label}: expected {diagnostic}, got {error}') from error
    raise ValueError(f'{label}: production instrumenter accepted instruction, expected {diagnostic}')


def check_candidates(prices, review):
    """Validate all candidates, including rows unseen on this compiler version."""
    modules = {}
    for opcode, (mnemonic, op_class, weight) in sorted(prices.items()):
        label = f'{opcode:#04x} {mnemonic}'
        immediate, malformed = _immediates(mnemonic)
        prefix = b'\xfd' + uleb(opcode)
        instruction = prefix + immediate
        module = _isolated(instruction)
        _reject(module, f'Unpriced SIMD instruction 0xfd {opcode:#x}', label, exact=True)
        if profile.SIMD_WEIGHTS.get(opcode) != weight:
            raise ValueError(f'{label}: {profile.SIMD_MODEL} disagrees with review price {weight}')
        profile.instrument(module, simd_model=profile.SIMD_MODEL)
        modules[label] = (module.hex(), True)
        if malformed:
            invalid, diagnostic = malformed
            bad = _isolated(prefix + invalid)
            _reject(bad, diagnostic, label)
            modules[f'{label} invalid'] = (bad.hex(), False)

        # A following opcode could accidentally complete a truncated immediate
        # in a function, so check truncations against an explicit reader end.
        for end in range(1, len(instruction)):
            try:
                profile._instruction(profile.Reader(instruction, end=end), -1)
            except ValueError as error:
                if 'Truncated' in str(error):
                    continue
                raise ValueError(f'{label}: wrong diagnostic at byte {end}: {error}') from error
            raise ValueError(f'{label}: accepted truncation at byte {end}')

        reader = review.Reader(instruction + OP['nop'])
        actual = review._instruction(reader, -1)
        if (actual != (op_class, (0xfd, opcode), None) or reader.position != len(instruction)
                or review.OP_WEIGHTS[0xfd, opcode] != weight):
            raise ValueError(f'{label}: candidate class, boundary or weight mismatch')

    # Use the engine as an independent validator of the isolated modules.
    result = subprocess.run(['node', '-e', """
        const modules = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
        for (const [label, [hex, expected]] of Object.entries(modules)) {
            if (WebAssembly.validate(Buffer.from(hex, 'hex')) !== expected)
                throw new Error('Engine validation disagrees for ' + label);
        }
    """], input=json.dumps(modules), capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError(result.stderr)
