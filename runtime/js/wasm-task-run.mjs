import {load, execute} from './wasm-tasks.mjs';
import {preopen} from './wasm-task-files.mjs';

try {
    const module = load(process.argv[2], 'threaded');
    const workers = Number(process.argv[3] ?? 1);
    const opened = preopen(process.argv.slice(4), workers);
    let report;
    try {
        report = await execute(module, true, workers, opened?.grants);
    } finally {
        opened?.dispose();
    }
    console.log(JSON.stringify(report));
} catch (error) {
    // The guest may already have published work. Never retry this invocation.
    console.error(error.message);
    process.exitCode = 1;
}
