// Typed command-line adapters; raw core-Wasm callers still own ABI validation.
export function scalarArgument(type, text) {
  if (type === 'f32' || type === 'f64') return Number(text);
  if (!['i8','u8','i16','u16','i32','u32','i64','u64','usize','bool'].includes(type))
    throw new Error(`Unsupported scalar argument type ${type}`);
  const raw = String(text).trim();
  if (!/^[+-]?[0-9]+$/.test(raw)) throw new Error(`${text} is not a decimal ${type} integer`);
  const value = BigInt(raw);
  const bits = type === 'usize' ? 64n : type === 'bool' ? 8n : BigInt(type.slice(1));
  const signed = type.startsWith('i');
  const low = signed ? -(1n << (bits - 1n)) : 0n;
  const high = type === 'bool' ? 1n : (1n << (bits - (signed ? 1n : 0n))) - 1n;
  if (value < low || value > high) throw new Error(`${text} is outside ${type} range`);
  return bits === 64n ? value : Number(value);
}
