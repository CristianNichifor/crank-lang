// node wasm-runs.mjs MODULE SIZES < INPUTS: run uni_run once for each input, in a new instance each time.
// SIZES is a JSON list with the length of each input. The first line of the output is a JSON list of
// [status, bytes written, whether all input was read]; after it comes what the runs wrote.
import {readFileSync, writeSync} from 'node:fs';
import {instantiate, nodeRandomFill} from '../../runtime/js/wasm-runtime.mjs';

const module = new WebAssembly.Module(readFileSync(process.argv[2]));
const given = readFileSync(0);
const answers = [], written = [];
let from = 0;
for (const size of JSON.parse(process.argv[3])) {
    const input = given.subarray(from, from + size), output = [];
    from += size;
    let offset = 0;
    const instance = await instantiate(module, text => { output.push(Buffer.from(text)); }, {
        randomFill: nodeRandomFill,
        read(target) {
            const count = Math.min(input.length - offset, target.length);
            target.set(input.subarray(offset, offset + count));
            offset += count;
            return count;
        },
        write(bytes) { output.push(Buffer.from(bytes)); return 0; },
        error() { return 0; },
    });
    const status = instance.exports.uni_run();
    const bytes = Buffer.concat(output);
    answers.push([status, bytes.length, offset === input.length]);
    written.push(bytes);
}
const all = Buffer.concat([Buffer.from(JSON.stringify(answers) + '\n'), ...written]);
for (let at = 0; at < all.length;) at += writeSync(1, all, at);
