// Host boundary for core Wasm: no JS representation of language objects.
// value rounded to precision significant digits, ties to even, as printf %e
// rounds the exact binary value; JS toExponential rounds ties upward.
function roundDigits(value, precision) {
  const bits = new DataView(new ArrayBuffer(8));
  bits.setFloat64(0, value);
  const raw = bits.getBigUint64(0);
  const biased = Number(raw >> 52n);
  let significand = raw & ((1n << 52n) - 1n);
  if (biased) significand += 1n << 52n;
  const power = (biased || 1) - 1023 - 52;
  // Convert m * 2^-k to (m * 5^k) * 10^-k without losing any bits.
  const exact = power < 0 ? significand * 5n ** BigInt(-power) : significand << BigInt(power);
  let digits = String(exact);
  let exponent = digits.length - 1 + Math.min(power, 0);
  if (digits.length > precision) {
    const divisor = 10n ** BigInt(digits.length - precision);
    let rounded = exact / divisor;
    const twiceRemainder = (exact % divisor) * 2n;
    if (twiceRemainder > divisor || (twiceRemainder === divisor && rounded % 2n === 1n)) ++rounded;
    digits = String(rounded);
    if (digits.length > precision) { ++exponent; digits = digits.slice(0, precision); }
  }
  return [digits.replace(/0+$/, '') || '0', exponent];
}
function formatFloat(value, width) {
  // The shortest digits that read back to value, laid out as core/format_float
  // prints them, so every backend writes the same text.
  if (Number.isNaN(value)) return 'nan';
  const sign = value < 0 || Object.is(value, -0) ? '-' : '';
  value = Math.abs(value);
  if (!Number.isFinite(value)) return sign + 'inf';
  if (value === 0) return sign + '0.0';
  let digits, exponent;
  for (let precision = 1; precision <= 17; ++precision) {
    [digits, exponent] = roundDigits(value, precision);
    const back = Number(digits[0] + '.' + digits.slice(1) + 'e' + exponent);
    if (width === 32 ? Math.fround(back) === value : back === value) break;
  }
  const point = exponent + 1;
  if (point < -3 || point > 16) {
    const lead = digits.length > 1 ? digits[0] + '.' + digits.slice(1) : digits;
    return sign + lead + 'e' + (exponent < 0 ? '-' : '+') + String(Math.abs(exponent)).padStart(2, '0');
  }
  if (point <= 0) return sign + '0.' + '0'.repeat(-point) + digits;
  if (point >= digits.length) return sign + digits.padEnd(point, '0') + '.0';
  return sign + digits.slice(0, point) + '.' + digits.slice(point);
}
// IO callbacks borrow their byte view only for the synchronous call. The next
// growth can detach its buffer. Copy bytes to keep them beyond the callback.
function synchronous(result) {
  if (result != null && typeof result.then === 'function') {
    Promise.resolve(result).catch(() => {});
    throw new TypeError('Wasm host callbacks must be synchronous');
  }
  return result;
}

function status(value) {
  const result = synchronous(value);
  if (!Number.isInteger(result) || result < -2147483648 || result > 2147483647)
    throw new TypeError('Wasm IO callback must return a signed i32');
  return result;
}

const utf8 = new TextDecoder('utf-8');

export function decodeOutput(bytes) {
  // Language output treats each leading BOM as text. Decoders differ on
  // whether they consume it, so pass only the suffix to the decoder.
  let start = 0;
  while (bytes[start] === 0xef && bytes[start + 1] === 0xbb && bytes[start + 2] === 0xbf)
    start += 3;
  if (!start) return utf8.decode(bytes);
  return '\uFEFF'.repeat(start / 3) + utf8.decode(bytes.subarray(start));
}

export async function instantiate(bytes, write = text => console.log(text), io = {}) {
  let memory;
  const view = (ptr, len) => new Uint8Array(memory.buffer, ptr >>> 0, len >>> 0);
  const imports = {env: {
    read(ptr, capacity) {
      if (!io.read) return -1;
      const count = status(io.read(view(ptr, capacity)));
      if (count > (capacity >>> 0)) throw new WebAssembly.RuntimeError('Read count exceeds capacity');
      return count;
    },
    write_bytes(ptr, length) {
      return io.write ? status(io.write(view(ptr, length))) : -1;
    },
    write(ptr, len) { synchronous(write(decodeOutput(view(ptr, len)))); },
    number(value, precision) { synchronous(write(formatFloat(value, precision))); },
    integer(value, unsigned) { synchronous(write(String(unsigned ? BigInt.asUintN(64, value) : value))); },
  }};
  const result = await WebAssembly.instantiate(bytes, imports);
  const instance = result.instance ?? result;
  memory = instance.exports.memory;

  // A nested public entry could reset the guest stack under an active caller.
  // Expose the same guarded function even when the host caches exports early.
  let active = false;
  const guarded = Object.create(null);
  for (const [name, value] of Object.entries(instance.exports)) {
    guarded[name] = typeof value !== 'function' ? value : (...args) => {
      if (active) throw new WebAssembly.RuntimeError('Reentrant Wasm invocation');
      active = true;
      try { return value(...args); }
      finally { active = false; }
    };
  }
  Object.freeze(guarded);
  return new Proxy(instance, {
    get(target, key) { return key === 'exports' ? guarded : Reflect.get(target, key, target); },
  });
}
