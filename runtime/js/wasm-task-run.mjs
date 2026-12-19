import {load, execute} from './wasm-tasks.mjs';

try {
    const module = load(process.argv[2], 'threaded');
    console.log(JSON.stringify(await execute(module, true, Number(process.argv[3] ?? 1))));
} catch (error) {
    // The guest may already have published work. Never retry this invocation.
    console.error(error.message);
    process.exitCode = 1;
}
