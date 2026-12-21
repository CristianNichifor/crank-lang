import {readFileSync} from 'node:fs';
import {parseRunnerArgs, preopen, writeRunnerReport} from './wasm-task-files.mjs';
import {execute} from './wasm-direct-tasks.mjs';

try {
    const module = new WebAssembly.Module(readFileSync(process.argv[2]));
    const workers = Number(process.argv[3]);
    const {args, reportFile} = parseRunnerArgs(process.argv.slice(5));
    const opened = preopen(args, Number(process.argv[4]));
    let output;
    try {
        output = await execute(module, workers, opened?.grants);
    } finally {
        opened?.dispose();
    }
    const {result, submissions, threadIds} = output;
    const report = {result, submissions, threadId: threadIds[0]};
    if (opened) {
        report.fileReadsByLane = Array.from(opened.grants.reads);
        if (opened.grants.writes.some(Boolean)) report.fileWritesByLane = Array.from(opened.grants.writes);
    }
    // Match the Clang command even when a narrow program needs fewer
    // stack pages than the requested maximum.
    if (Number(process.argv[4]) > 1) report.threadIds = threadIds;
    writeRunnerReport(report, reportFile);
} catch (error) {
    console.error(error.message);
    process.exitCode = 1;
}
