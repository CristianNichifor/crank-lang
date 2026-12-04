// GJS exposes synchronous SpiderMonkey Wasm constructors. Bind the core env
// imports directly and return raw output bytes and numeric events to the oracle.
import GLib from 'gi://GLib';

const [, binary] = GLib.file_get_contents(ARGV[0]);
const module = new WebAssembly.Module(binary);
const input = Uint8Array.of(0, 255, 128);
let offset = 0;
const events = [];
let memory;
const view = (ptr, length) => new Uint8Array(memory.buffer, ptr >>> 0, length >>> 0);
const instance = new WebAssembly.Instance(module, {env: {
    read(ptr, capacity) {
        if (offset === input.length) return 0;
        view(ptr, capacity)[0] = input[offset++];
        return 1;
    },
    write_bytes(ptr, length) { events.push([...view(ptr, length)]); return 0; },
    write(ptr, length) { events.push([...view(ptr, length)]); },
    integer(value, unsigned) {
        events.push({integer: String(unsigned ? BigInt.asUintN(64, value) : value)});
    },
    number(value, precision) {
        events.push({float: Object.is(value, -0) ? '-0' : String(value), precision});
    },
}});
memory = instance.exports.memory;
const status = instance.exports.uni_run();
const echo = events.splice(0);
instance.exports.uni_format_values();
print(JSON.stringify({status, echo, formatted: events}));
