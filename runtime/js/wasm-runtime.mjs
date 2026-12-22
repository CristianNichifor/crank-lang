// Host boundary for core Wasm: no JS representation of language objects.
// formatFloat mirrors core/format_float (Ryu) function for function, as
// float_text.py does for the interpreter. Its power-of-five tables follow the
// formula of tools/gen_pow5_tables.py, built on first use; tests compare the
// three against each other.
let pow5Tables = null;
function pow5() {
  if (pow5Tables) return pow5Tables;
  const bitLength = value => value.toString(2).length;
  const inverse = [], split = [];
  for (let q = 0n; q < 342n; ++q) {
    const p = 5n ** q;
    inverse.push((1n << BigInt(bitLength(p) - 1 + 125)) / p + 1n);
  }
  for (let i = 0n; i < 326n; ++i) {
    const p = 5n ** i, n = BigInt(bitLength(p));
    split.push(n >= 125n ? p >> (n - 125n) : p << (125n - n));
  }
  return (pow5Tables = {inverse, split});
}
const MASK64 = (1n << 64n) - 1n;
const pow5Bits = e => ((e * 1217359) >> 19) + 1;
const log10Pow2 = e => Math.floor((e * 78913) / 2 ** 18);
const log10Pow5 = e => Math.floor((e * 732923) / 2 ** 20);
function pow5Factor(value) {
  let count = 0;
  while (value % 5n === 0n) { value /= 5n; ++count; }
  return count;
}
const mulShift64 = (m, multiplier, shift) => ((m * multiplier) >> BigInt(shift)) & MASK64;
function mulShift32(m, factor, shift) {
  const low = m * (factor & 0xFFFFFFFFn), high = m * (factor >> 32n);
  return (((low >> 32n) + high) & MASK64) >> BigInt(shift - 32);
}
function shortestDigits(vr, vp, vm, acceptBounds, vmZeros, vrZeros, lastRemoved) {
  let removed = 0;
  if (vmZeros || vrZeros) {
    while (vp / 10n > vm / 10n) {
      vmZeros = vmZeros && vm % 10n === 0n;
      vrZeros = vrZeros && lastRemoved === 0n;
      lastRemoved = vr % 10n; vr /= 10n; vp /= 10n; vm /= 10n; ++removed;
    }
    if (vmZeros) {
      while (vm % 10n === 0n) {
        vrZeros = vrZeros && lastRemoved === 0n;
        lastRemoved = vr % 10n; vr /= 10n; vp /= 10n; vm /= 10n; ++removed;
      }
    }
    if (vrZeros && lastRemoved === 5n && vr % 2n === 0n) lastRemoved = 4n;
    let value = vr;
    if ((vr === vm && (!acceptBounds || !vmZeros)) || lastRemoved >= 5n) ++value;
    return [value, removed];
  }
  while (vp / 10n > vm / 10n) { lastRemoved = vr % 10n; vr /= 10n; vp /= 10n; vm /= 10n; ++removed; }
  let value = vr;
  if (vr === vm || lastRemoved >= 5n) ++value;
  return [value, removed];
}
function decimalText(value, exponent) {
  const digits = String(value), count = digits.length, k = exponent + count;
  if (k > -4 && k <= 16) {
    if (k <= 0) return '0.' + '0'.repeat(-k) + digits;
    if (k >= count) return digits + '0'.repeat(k - count) + '.0';
    return digits.slice(0, k) + '.' + digits.slice(k);
  }
  const lead = count > 1 ? digits[0] + '.' + digits.slice(1) : digits;
  const e = k - 1;
  return lead + 'e' + (e < 0 ? '-' : '+') + String(Math.abs(e)).padStart(2, '0');
}
function f64Finite(m2, e2, narrowLow) {
  const e = e2 + 2;
  if (e <= 0 && e >= -52) {
    const shift = BigInt(-e);
    if ((m2 & ((1n << shift) - 1n)) === 0n) return String(m2 >> shift) + '.0';
  }
  const {inverse, split} = pow5();
  const even = (m2 & 1n) === 0n, mv = 4n * m2, mmShift = narrowLow ? 1n : 0n;
  let vr, vp, vm, e10, vmZeros = false, vrZeros = false;
  if (e2 >= 0) {
    let q = log10Pow2(e2);
    if (e2 > 3) --q;
    e10 = q;
    const i = -e2 + q + 125 + pow5Bits(q) - 1, power = inverse[q];
    vr = mulShift64(mv, power, i); vp = mulShift64(mv + 2n, power, i); vm = mulShift64(mv - 1n - mmShift, power, i);
    if (q <= 21) {
      if (mv % 5n === 0n) vrZeros = pow5Factor(mv) >= q;
      else if (even) vmZeros = pow5Factor(mv - 1n - mmShift) >= q;
      else if (pow5Factor(mv + 2n) >= q) --vp;
    }
  } else {
    let q = log10Pow5(-e2);
    if (-e2 > 1) --q;
    e10 = q + e2;
    const i = -e2 - q, j = q - (pow5Bits(i) - 125), power = split[i];
    vr = mulShift64(mv, power, j); vp = mulShift64(mv + 2n, power, j); vm = mulShift64(mv - 1n - mmShift, power, j);
    if (q <= 1) {
      vrZeros = true;
      if (even) vmZeros = mmShift === 1n; else --vp;
    } else if (q < 63) {
      vrZeros = (mv & ((1n << BigInt(q)) - 1n)) === 0n;
    }
  }
  const [value, removed] = shortestDigits(vr, vp, vm, even, vmZeros, vrZeros, 0n);
  return decimalText(value, e10 + removed);
}
function f32Finite(m2, e2, narrowLow) {
  const {inverse, split} = pow5();
  const even = (m2 & 1n) === 0n, mv = 4n * m2, mmShift = narrowLow ? 1n : 0n;
  let vr, vp, vm, e10, vmZeros = false, vrZeros = false, lastRemoved = 0n;
  if (e2 >= 0) {
    const q = log10Pow2(e2);
    e10 = q;
    const i = -e2 + q + 61 + pow5Bits(q) - 1, factor = (inverse[q] >> 64n) + 1n;
    vr = mulShift32(mv, factor, i); vp = mulShift32(mv + 2n, factor, i); vm = mulShift32(mv - 1n - mmShift, factor, i);
    if (q !== 0 && (vp - 1n) / 10n <= vm / 10n) {
      const l = 61 + pow5Bits(q - 1) - 1;
      lastRemoved = mulShift32(mv, (inverse[q - 1] >> 64n) + 1n, -e2 + q - 1 + l) % 10n;
    }
    if (q <= 9) {
      if (mv % 5n === 0n) vrZeros = pow5Factor(mv) >= q;
      else if (even) vmZeros = pow5Factor(mv - 1n - mmShift) >= q;
      else if (pow5Factor(mv + 2n) >= q) --vp;
    }
  } else {
    const q = log10Pow5(-e2);
    e10 = q + e2;
    const i = -e2 - q, j = q - (pow5Bits(i) - 61), factor = split[i] >> 64n;
    vr = mulShift32(mv, factor, j); vp = mulShift32(mv + 2n, factor, j); vm = mulShift32(mv - 1n - mmShift, factor, j);
    if (q !== 0 && (vp - 1n) / 10n <= vm / 10n) {
      const j1 = q - 1 - (pow5Bits(i + 1) - 61);
      lastRemoved = mulShift32(mv, split[i + 1] >> 64n, j1) % 10n;
    }
    if (q <= 1) {
      vrZeros = true;
      if (even) vmZeros = mmShift === 1n; else --vp;
    } else if (q < 31) {
      vrZeros = (mv & ((1n << BigInt(q - 1)) - 1n)) === 0n;
    }
  }
  const [value, removed] = shortestDigits(vr, vp, vm, even, vmZeros, vrZeros, lastRemoved);
  return decimalText(value, e10 + removed);
}
export function formatFloat(value, width) {
  const view = new DataView(new ArrayBuffer(8));
  let negative, biased, mantissa, top, hidden, bias, subnormal;
  if (width === 32) {
    view.setFloat32(0, value);
    const bits = view.getUint32(0);
    negative = bits >>> 31; biased = (bits >>> 23) & 255; mantissa = BigInt(bits & 8388607);
    [top, hidden, bias, subnormal] = [255, 8388608n, 152, -151];
  } else {
    view.setFloat64(0, value);
    const bits = view.getBigUint64(0);
    negative = Number(bits >> 63n); biased = Number((bits >> 52n) & 2047n); mantissa = bits & 4503599627370495n;
    [top, hidden, bias, subnormal] = [2047, 4503599627370496n, 1077, -1076];
  }
  if (biased === top) return mantissa ? 'nan' : (negative ? '-inf' : 'inf');
  const sign = negative ? '-' : '';
  if (biased === 0 && mantissa === 0n) return sign + '0.0';
  const finite = width === 32 ? f32Finite : f64Finite;
  if (biased === 0) return sign + finite(mantissa, subnormal, true);
  return sign + finite(mantissa + hidden, biased - bias, mantissa !== 0n || biased <= 1);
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
// Environment names match exactly. Preserve a leading BOM and never substitute U+FFFD.
let envName;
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

// Where each function of a Direct Wasm debug module is declared: the custom
// section "crank.places", a vector of (function index, text). Other modules
// have none (HOST-ABI.md, "Debug data").
function declaredPlaces(module) {
  const places = new Map();
  try {
    for (const section of WebAssembly.Module.customSections(module, 'crank.places')) {
      const bytes = new Uint8Array(section);
      let at = 0;
      const number = () => {
        let value = 0, shift = 0, byte;
        do { byte = bytes[at++]; value |= (byte & 127) << shift; shift += 7; } while (byte & 128);
        return value >>> 0;
      };
      for (let left = number(); left > 0; left--) {
        const index = number(), length = number();
        places.set(index, utf8.decode(bytes.subarray(at, at + length)));
        at += length;
      }
    }
  } catch { /* a module without places reports none */ }
  return places;
}

// The source line of each statement of a Direct Wasm debug module: the custom
// section "crank.lines", files and then (offset step, file + 1, line) in
// offset order, file 0 for code without a line (HOST-ABI.md, "Debug data").
function sourceLines(module) {
  const files = [], rows = [];
  try {
    for (const section of WebAssembly.Module.customSections(module, 'crank.lines')) {
      const bytes = new Uint8Array(section);
      let at = 0, offset = 0;
      const number = () => {
        let value = 0, shift = 0, byte;
        do { byte = bytes[at++]; value += (byte & 127) * 2 ** shift; shift += 7; } while (byte & 128);
        return value;
      };
      for (let left = number(); left > 0; left--) {
        const length = number();
        files.push(utf8.decode(bytes.subarray(at, at + length)));
        at += length;
      }
      for (let left = number(); left > 0; left--) {
        offset += number();
        rows.push([offset, number(), number()]);
      }
    }
  } catch { /* a module without lines reports none */ }
  return {files, rows};
}

// The line of the innermost frame on an engine stack trace that has one.
// Engines write a frame as wasm-function[index]:0xOFFSET, the offset counted
// from the start of the module; the last statement at or before it is the line.
function lineOf(error, module) {
  if (!module || typeof error?.stack !== 'string') return '';
  const {files, rows} = sourceLines(module);
  if (!rows.length) return '';
  for (const [, text] of error.stack.matchAll(/wasm-function\[\d+\]:0x([0-9a-f]+)/gi)) {
    const offset = parseInt(text, 16);
    let low = 0, high = rows.length;
    while (low < high) {
      const middle = (low + high) >> 1;
      if (rows[middle][0] <= offset) low = middle + 1; else high = middle;
    }
    const row = rows[low - 1];
    if (row && row[1]) return `${files[row[1] - 1]}:${row[2]}: `;
  }
  return '';
}

// The innermost function on an engine stack trace that the module places.
// V8, SpiderMonkey and JavaScriptCore all write frames as wasm-function[index].
function placeOf(error, module) {
  if (!module || typeof error?.stack !== 'string') return '';
  const places = declaredPlaces(module);
  if (!places.size) return '';
  for (const [, index] of error.stack.matchAll(/wasm-function\[(\d+)\]/g))
    if (places.has(Number(index))) return places.get(Number(index)) + ': ';
  return '';
}

// What a trap reports (HOST-ABI.md, "Trap reports"). A debug module leaves the
// line for a failed check in its memory; running out of engine stack has no
// check, so its engine error becomes the trap R011, placed at the function
// that overflowed when the module says where it is. Other errors pass through.
function reportedTrap(error, exports, module) {
  if (error instanceof WebAssembly.RuntimeError) {
    let report = '';
    try {
      const start = exports.trap_report?.() >>> 0;
      if (start) {
        const bytes = new Uint8Array(exports.memory.buffer, start);
        report = utf8.decode(bytes.slice(0, bytes.indexOf(0))).trimEnd();
      }
    } catch { /* keep the engine's own error */ }
    if (report) error.message = error.trapReport = report;
    else {
      // Prefer a statement over a declaration. A debug module without
      // --line-table can still locate the function containing the fault.
      const location = lineOf(error, module) || placeOf(error, module);
      if (location) error.message = location + error.message;
    }
    return error;
  }
  // V8 and JavaScriptCore throw a RangeError, SpiderMonkey an InternalError.
  if (!/call stack size exceeded|too much recursion/i.test(error?.message)) return error;
  const trap = new WebAssembly.RuntimeError(placeOf(error, module) + 'error[R011]: Stack overflow', {cause: error});
  trap.trapReport = trap.message;
  return trap;
}

// The Node runners opt in explicitly. No provider is accessed until a fill.
export function nodeRandomFill(destination) {
  try {
    const provider = globalThis.crypto;
    if (typeof provider?.getRandomValues !== 'function') return -2;
    provider.getRandomValues(destination);
    return 0;
  } catch (error) {
    if (error?.name === 'NotAllowedError' || error?.name === 'SecurityError') return -5;
    if (error?.name === 'NotSupportedError') return -2;
    return -1;
  }
}

export async function instantiate(bytes, write = text => console.log(text), io = {}) {
  let memory;
  const view = (ptr, len) => new Uint8Array(memory.buffer, ptr >>> 0, len >>> 0);
  // One explicit network grant per instance. A failed claim or close cannot
  // be replayed, even if the host callback throws or returns an invalid status.
  let attempted = false, network;
  function transfer(ptr, length, reading, cancel = 0n) {
    if (!network) return -1;
    const offset = ptr >>> 0, count = length >>> 0;
    const buffer = memory.buffer, size = buffer.byteLength;
    if (offset > size || count > size - offset)
      throw new WebAssembly.RuntimeError('Network range exceeds memory');
    if (!count) return 0;
    // Match the native single-call limit. Neither callback gets a view of
    // guest memory. A short read publishes only its initialized prefix.
    const limit = Math.min(count, 65536);
    const guest = new Uint8Array(buffer, offset, limit);
    const bytes = reading ? new Uint8Array(limit) : guest.slice();
    // Only odd live-clock tokens carry a real monotonic deadline. Never
    // delegate such a wait to an ordinary (potentially blocking) provider.
    if (cancel === 2n) return -2;
    if (cancel < 0n || cancel === 1n || cancel === 3n) return -1;
    const timed = (cancel & 1n) !== 0n;
    let result;
    if (timed) {
      const until = (cancel >> 1n) - 2n;
      if (imports.env.monotonic_ns() >= until) return -2;
      const wait = reading ? network.readUntil : network.writeUntil;
      if (typeof wait !== 'function') return -1;
      result = status(wait.call(network, bytes, until));
    } else {
      result = status(reading ? network.read(bytes) : network.write(bytes));
    }
    if (memory.buffer !== buffer || memory.buffer.byteLength !== size || bytes.byteLength !== limit)
      throw new WebAssembly.RuntimeError('Network buffer changed during transfer');
    if (result < (timed ? -2 : -1) || result > limit) throw new TypeError('Invalid network transfer count');
    if (reading && result > 0) guest.set(bytes.subarray(0, result));
    return result;
  }
  const imports = {env: {
    net_take() {
      if (attempted) return -1;
      attempted = true;
      const provider = Object.hasOwn(io, 'network') && io.network;
      if (!provider || !['take', 'read', 'write', 'close'].every(name => typeof provider[name] === 'function'))
        return -1;
      const mode = status(provider.take());
      if (mode < -1 || mode > 3) throw new TypeError('Invalid network grant mode');
      if (mode >= 0) network = provider;
      return mode;
    },
    net_read(ptr, length) { return transfer(ptr, length, true); },
    net_write(ptr, length) { return transfer(ptr, length, false); },
    net_read_cancel(ptr, length, cancel) { return transfer(ptr, length, true, cancel); },
    net_write_cancel(ptr, length, cancel) { return transfer(ptr, length, false, cancel); },
    net_close(handle) {
      if (!network || handle !== 1) return -1;
      const provider = network;
      network = undefined;
      const result = status(provider.close(handle));
      if (result !== -1 && result !== 0) throw new TypeError('Invalid network close status');
      return result;
    },
    read(ptr, capacity) {
      if (!io.read) return -1;
      const count = status(io.read(view(ptr, capacity)));
      if (count > (capacity >>> 0)) throw new WebAssembly.RuntimeError('Read count exceeds capacity');
      return count;
    },
    random_fill(ptr, length) {
      const offset = ptr >>> 0, count = length >>> 0;
      const buffer = memory.buffer, size = buffer.byteLength;
      if (count > 65536 || offset > size || count > size - offset)
        throw new WebAssembly.RuntimeError('Random fill range exceeds memory or chunk limit');
      if (!count) return 0;
      if (!io.randomFill) return -2;
      const result = status(io.randomFill(new Uint8Array(buffer, offset, count)));
      if (memory.buffer !== buffer || memory.buffer.byteLength !== size)
        throw new WebAssembly.RuntimeError('Wasm memory grew during random fill');
      return result === 0 || result === -2 || result === -5 ? result : -1;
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
      const key = view(namePtr, nameLength).slice();
      let name;
      envName ??= new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
      try { name = envName.decode(key); }
      catch (error) {
        if (error instanceof TypeError) return -1; // No JS string has this UTF-8 encoding.
        throw error;
      }
      const value = io.env && Object.hasOwn(io.env, name) ? io.env[name] : undefined;
      if (value === undefined) return -1;
      const payload = encodeStrings(value);
      view(ptr, Math.min(payload.length, capacity >>> 0)).set(payload.subarray(0, capacity >>> 0));
      return payload.length;
    },
    write_error(ptr, length) {
      return io.error ? status(io.error(view(ptr, length))) : -1;
    },
    // core.fs: io.files = {openPath(pathBytes, directory), read(handle, view), write(handle, view), sync(handle),
    // readAt(handle, view, position as a BigInt), close(handle)}. openPath returns a non-negative handle or a negative status; read a count, 0 at EOF, or negative.
    // -2 tells the module that this host supplies no such files at all.
    path_open(ptr, length, directory) {
      return io.files?.openPath ? status(io.files.openPath(view(ptr, length).slice(), directory !== 0)) : -2;
    },
    file_read(handle, ptr, capacity) {
      if (!io.files) return -1;
      const count = status(io.files.read(handle, view(ptr, capacity)));
      if (count > (capacity >>> 0)) throw new WebAssembly.RuntimeError('Read count exceeds capacity');
      return count;
    },
    file_read_at(handle, ptr, capacity, at) {
      if (!io.files?.readAt) return -1;
      const count = status(io.files.readAt(handle, view(ptr, capacity), BigInt.asUintN(64, at)));
      if (count > (capacity >>> 0)) throw new WebAssembly.RuntimeError('Read count exceeds capacity');
      return count;
    },
    file_write(handle, ptr, length) {
      return io.files ? status(io.files.write(handle, view(ptr, length))) : -1;
    },
    file_close(handle) {
      return io.files ? status(io.files.close(handle)) : -1;
    },
    file_sync(handle) {
      return io.files?.sync ? status(io.files.sync(handle)) : -1;
    },
    file_modified_ns(handle, ptr, capacity) {
      if (handle < 0 || capacity < 8) return -1;
      if (!io.files?.modifiedNs) return -2;
      const result = synchronous(io.files.modifiedNs(handle));
      const code = status(result.status);
      if (code !== 0) return code;
      const nanos = result.nanos;
      if (typeof nanos !== 'bigint' || BigInt.asIntN(64, nanos) !== nanos) return -2;
      new DataView(memory.buffer, ptr >>> 0, 8).setBigInt64(0, nanos, true);
      return 0;
    },
    // Optional io.files.size(handle), a size or a negative status, and truncate(handle, size as a BigInt).
    file_size(handle) {
      if (!io.files?.size) return -1n;
      const size = BigInt(synchronous(io.files.size(handle)));
      // Reject values outside the ABI range before Wasm can wrap them to i64.
      return size >= 0n && size < (1n << 63n) ? size : -1n;
    },
    file_kind(handle) {
      if (handle < 0) return -1;
      return io.files?.kind ? status(io.files.kind(handle)) : -2;
    },
    file_truncate(handle, size) {
      // Wasm passes i64 as signed, so a negative value encodes a length of at least 2^63.
      return size >= 0n && io.files?.truncate ? status(io.files.truncate(handle, size)) : -1;
    },
    // core.dir: optional io.files.openBeneath(handle, pathBytes, directory), create(handle, pathBytes, how), mode(handle, pathBytes),
    // change(handle, pathBytes, change), rename(handle, fromBytes, toBytes) and list(handle).
    dir_create(handle, ptr, length, how) {
      return io.files?.create ? status(io.files.create(handle, view(ptr, length).slice(), how)) : -2;
    },
    dir_mode(handle, ptr, length) {
      return io.files?.mode ? status(io.files.mode(handle, view(ptr, length).slice())) : -2;
    },
    dir_change(handle, ptr, length, change) {
      return io.files?.change ? status(io.files.change(handle, view(ptr, length).slice(), change)) : -2;
    },
    dir_rename(handle, from, fromLength, to, toLength) {
      return io.files?.rename ? status(io.files.rename(handle, view(from, fromLength).slice(), view(to, toLength).slice())) : -2;
    },
    dir_open(handle, ptr, length, directory) {
      return io.files?.openBeneath ? status(io.files.openBeneath(handle, view(ptr, length).slice(), directory !== 0)) : -2;
    },
    dir_list(handle, ptr, capacity) {
      if (!io.files?.list) return -2;
      const payload = synchronous(io.files.list(handle));
      if (typeof payload === 'number' && payload < 0) return status(payload);
      if (!payload) return -1;
      view(ptr, Math.min(payload.length, capacity >>> 0)).set(payload.subarray(0, capacity >>> 0));
      return payload.length;
    },
    write(ptr, len) { synchronous(write(decodeOutput(view(ptr, len)))); },
    number(value, precision) { synchronous(write(formatFloat(value, precision))); },
    integer(value, unsigned) { synchronous(write(String(unsigned ? BigInt.asUintN(64, value) : value))); },
    monotonic_ns() {
      return io.monotonic_ns ? BigInt.asIntN(64, BigInt(synchronous(io.monotonic_ns())))
        : typeof process !== 'undefined' ? BigInt.asIntN(64, process.hrtime.bigint())
        : BigInt(Math.floor(performance.now() * 1e6));
    },
    wall_ns() {
      return io.wall_ns ? BigInt.asIntN(64, BigInt(synchronous(io.wall_ns()))) : BigInt(Date.now()) * 1000000n;
    },
    sleep_ns(nanos) {
      if (io.sleep_ns) return synchronous(io.sleep_ns(nanos));
      const milliseconds = Math.ceil(Number(nanos) / 1e6);
      if (milliseconds > 0) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, milliseconds);
    },
  }};
  const result = await WebAssembly.instantiate(bytes, imports);
  const instance = result.instance ?? result;
  const module = result.module ?? (bytes instanceof WebAssembly.Module ? bytes : null);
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
      catch (error) { throw reportedTrap(error, instance.exports, module); }
      finally { active = false; }
    };
  }
  Object.freeze(guarded);
  return new Proxy(instance, {
    get(target, key) { return key === 'exports' ? guarded : Reflect.get(target, key, target); },
  });
}
