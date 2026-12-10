// Host boundary for core Wasm: no JS representation of language objects.
function formatFloat(value, precision) {
  if (Number.isNaN(value)) return 'nan';
  if (!Number.isFinite(value)) return value < 0 ? '-inf' : 'inf';
  if (Object.is(value, -0)) return '-0';
  if (value === 0) return '0';
  // printf %g rounds the exact binary value to significant decimal digits,
  // with ties to even. JS toFixed/toExponential round halfway cases upward.
  const bits = new DataView(new ArrayBuffer(8));
  bits.setFloat64(0, Math.abs(value));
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
    if (digits.length > precision) ++exponent;
  }
  digits = digits.replace(/0+$/, '');
  const sign = value < 0 ? '-' : '';
  if (exponent < -4 || exponent >= precision) {
    const mantissa = digits.length > 1 ? digits[0] + '.' + digits.slice(1) : digits;
    return sign + mantissa + 'e' + (exponent < 0 ? '-' : '+') + String(Math.abs(exponent)).padStart(2, '0');
  }
  const point = exponent + 1;
  if (point <= 0) return sign + '0.' + '0'.repeat(-point) + digits;
  if (point >= digits.length) return sign + digits.padEnd(point, '0');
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
const encodeStrings = text => new TextEncoder().encode(text);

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
    // os.args / os.env: return the payload length (-1 unset, -2 failure), copy at most capacity bytes.
    args(ptr, capacity) {
      const payload = encodeStrings((io.args ?? []).map(arg => arg + '\0').join(''));
      view(ptr, Math.min(payload.length, capacity >>> 0)).set(payload.subarray(0, capacity >>> 0));
      return payload.length;
    },
    env(namePtr, nameLength, ptr, capacity) {
      const name = utf8.decode(view(namePtr, nameLength).slice());
      const value = io.env && Object.hasOwn(io.env, name) ? io.env[name] : undefined;
      if (value === undefined) return -1;
      const payload = encodeStrings(value);
      view(ptr, Math.min(payload.length, capacity >>> 0)).set(payload.subarray(0, capacity >>> 0));
      return payload.length;
    },
    write_error(ptr, length) {
      return io.error ? status(io.error(view(ptr, length))) : -1;
    },
    // core.fs: io.files = {open(pathBytes, write), read(handle, view), write(handle, view), close(handle)}.
    // open returns a non-negative handle or a negative status; read a count, 0 at EOF, or negative.
    file_open(ptr, length, write) {
      // -2 tells the module that this host supplies no file system at all.
      return io.files ? status(io.files.open(view(ptr, length).slice(), write !== 0)) : -2;
    },
    file_read(handle, ptr, capacity) {
      if (!io.files) return -1;
      const count = status(io.files.read(handle, view(ptr, capacity)));
      if (count > (capacity >>> 0)) throw new WebAssembly.RuntimeError('Read count exceeds capacity');
      return count;
    },
    file_write(handle, ptr, length) {
      return io.files ? status(io.files.write(handle, view(ptr, length))) : -1;
    },
    file_close(handle) {
      return io.files ? status(io.files.close(handle)) : -1;
    },
    write(ptr, len) { synchronous(write(decodeOutput(view(ptr, len)))); },
    number(value, precision) { synchronous(write(formatFloat(value, precision === 32 ? 9 : 17))); },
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
