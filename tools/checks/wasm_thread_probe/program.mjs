// Fresh memory per run. Only programs without host effects beyond task
// dispatch are eligible for independent differential execution.
import {load, checkLayout, execute} from '../../../runtime/js/wasm-tasks.mjs';

try {
    const module = load(process.argv[2], 'threaded');
    if (process.argv[3] === 'run') {
        console.log(JSON.stringify(await execute(module, true)));
    } else {
        const plain = load(process.argv[2], 'scalar');
        const scalarGuest = new WebAssembly.Instance(plain).exports;
        checkLayout(scalarGuest);
        const scalar = scalarGuest.uni_run();
        const refused = await execute(module, false);
        const worker = await execute(module, true);
        if (scalar !== refused.result || scalar !== worker.result || refused.submissions !== worker.submissions)
            throw new Error('scalar, refusal and worker paths disagree');
        console.log(JSON.stringify({scalar, refused: refused.result, threaded: worker.result,
                                    submissions: worker.submissions, workerThreadId: worker.threadId}));
    }
} catch (error) {
    console.error(error.message);
    process.exitCode = 1;
}
