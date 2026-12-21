import {load, execute} from './wasm-tasks.mjs';
import {parseRunnerArgs, preopen, writeRunnerReport} from './wasm-task-files.mjs';

try {
    const module = load(process.argv[2], 'threaded');
    const workers = Number(process.argv[3] ?? 1);
    const {args, reportFile} = parseRunnerArgs(process.argv.slice(4));
    const opened = preopen(args, workers);
    let report;
    try {
        report = await execute(module, true, workers, opened?.grants);
    } finally {
        opened?.dispose();
    }
    writeRunnerReport(report, reportFile);
} catch (error) {
    // The guest may already have published work. Never retry this invocation.
    console.error(error.message);
    process.exitCode = 1;
}
