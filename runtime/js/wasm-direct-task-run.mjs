import {readFileSync} from 'node:fs';
import {execute} from './wasm-direct-tasks.mjs';

try {
    const module = new WebAssembly.Module(readFileSync(process.argv[2]));
    const {result, submissions, threadIds} = await execute(module, Number(process.argv[3]));
    const report = {result, submissions, threadId: threadIds[0]};
    // Match the Clang command even when a narrow program needs fewer
    // stack pages than the requested maximum.
    if (Number(process.argv[4]) > 1) report.threadIds = threadIds;
    console.log(JSON.stringify(report));
} catch (error) {
    console.error(error.message);
    process.exitCode = 1;
}
