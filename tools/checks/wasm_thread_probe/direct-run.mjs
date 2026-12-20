import {readFileSync} from 'node:fs';
import {execute} from './direct-pool.mjs';

try {
    const module = new WebAssembly.Module(readFileSync(process.argv[2]));
    console.log(JSON.stringify(await execute(module, Number(process.argv[3]))));
} catch (error) {
    console.error(error.message);
    process.exitCode = 1;
}
