// Host boundary for core Wasm: output only; no JS representation of language objects.
function formatFloat(value, precision) {
  if (Number.isNaN(value)) return 'nan';
  if (!Number.isFinite(value)) return value < 0 ? '-inf' : 'inf';
  if (Object.is(value, -0)) return '-0';
  if (value === 0) return '0';
  const rounded = value.toExponential(precision - 1);
  const [mantissa, exponentText] = rounded.split('e');
  const exponent = Number(exponentText);
  const strip = s => s.includes('.') ? s.replace(/0+$/, '').replace(/\.$/, '') : s;
  if (exponent < -4 || exponent >= precision) {
    return strip(mantissa) + 'e' + (exponent < 0 ? '-' : '+') + String(Math.abs(exponent)).padStart(2, '0');
  }
  return strip(value.toFixed(Math.max(0, precision - exponent - 1)));
}
export async function instantiate(bytes, write = text => console.log(text), io = {}) {
  let memory;
  const decoder = new TextDecoder();
  const imports = {env: {
    read(ptr, capacity) { return io.read ? io.read(new Uint8Array(memory.buffer,ptr>>>0,capacity>>>0)) : -1; },
    write_bytes(ptr, length) { return io.write ? io.write(new Uint8Array(memory.buffer,ptr>>>0,length>>>0)) : -1; },
    write(ptr, len) { write(decoder.decode(new Uint8Array(memory.buffer, ptr >>> 0, len >>> 0))); },
    number(value, precision) { write(formatFloat(value, precision === 32 ? 9 : 17)); },
    integer(value, unsigned) { write(String(unsigned ? BigInt.asUintN(64, value) : value)); },
  }};
  const {instance} = await WebAssembly.instantiate(bytes, imports);
  memory = instance.exports.memory;
  return instance;
}
