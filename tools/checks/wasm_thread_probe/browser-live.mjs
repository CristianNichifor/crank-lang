// Optional local browser verification. Run run.py first to build the fixtures.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFileSync} from 'node:fs';
import {createServer} from 'node:http';
import {createRequire} from 'node:module';
import {setTimeout as delay} from 'node:timers/promises';
import {pathToFileURL} from 'node:url';

const [executablePath, ...args] = process.argv.slice(2);
if (!executablePath) throw new Error('Usage: node browser-live.mjs /path/to/chromium [browser flags]');
const require = createRequire(import.meta.url);
const {launch} = await import(pathToFileURL(require.resolve('puppeteer-core')));
const modes = ['isolated', 'unisolated', 'denied'];
const files = new Map();
for (const name of ['browser.mjs', 'browser-worker.mjs', 'scalar.wasm', 'threaded.wasm']) {
    const prefix = name.endsWith('.wasm') ? '../../../outputs/wave2/wasm-thread-probe/' : '';
    files.set('/' + name, readFileSync(new URL(prefix + name, import.meta.url)));
}
const server = createServer(({url}, response) => {
    response.setHeader('Cache-Control', 'no-store');
    if (url !== '/unisolated') {
        response.setHeader('Cross-Origin-Opener-Policy', 'same-origin');
        response.setHeader('Cross-Origin-Embedder-Policy', 'require-corp');
    }
    if (url === '/denied') response.setHeader('Content-Security-Policy', "worker-src 'none'");
    if (files.has(url)) {
        response.setHeader('Content-Type', url.endsWith('.wasm') ? 'application/wasm' : 'text/javascript');
        response.end(files.get(url));
    } else if (modes.some(mode => url === '/' + mode)) {
        response.setHeader('Content-Type', 'text/html');
        response.end('<!doctype html><title>Crank worker probe</title>');
    } else {
        response.writeHead(404).end();
    }
});

async function exercise(threaded) {
    const {runBrowserProbe, runBrowserBatch} = await import('/browser.mjs');
    const binaries = await Promise.all(['scalar', 'threaded'].map(async name => {
        const response = await fetch('/' + name + '.wasm');
        if (!response.ok) throw new Error('Missing binary');
        return response.arrayBuffer();
    }));
    const single = await runBrowserProbe(...binaries);
    const jobs = Array.from({length: 32}, (_, i) => threaded && i % 3 === 1 ? 'cancel-peer' : 'run');
    let ticks = 0;
    const timer = setInterval(() => ++ticks, 1);
    const runs = await runBrowserBatch(...binaries, jobs);
    clearInterval(timer);

    // Corrupt just the token on the second request at the page/worker boundary.
    // The owner must reject the stale request and never replay the first job.
    let error;
    const original = Worker.prototype.postMessage;
    if (threaded) Worker.prototype.postMessage = function (message, ...rest) {
        if (message.run && message.token === 2) message = {...message, token: 1};
        return original.call(this, message, ...rest);
    };
    try {
        await runBrowserBatch(...binaries, threaded ? ['run', 'run'] : ['run', 'cancel-peer']);
    } catch (failure) {
        error = failure.message;
    } finally {
        Worker.prototype.postMessage = original;
    }
    return {single, runs, ticks, error, isolated: crossOriginIsolated};
}

async function verify(page, mode) {
    const threaded = mode === 'isolated';
    const expectedMode = threaded ? 'threaded' : 'scalar';
    let created = 0;
    page.on('workercreated', () => ++created);
    await page.goto('http://127.0.0.1:' + server.address().port + '/' + mode);
    const info = await page.evaluate(exercise, threaded);
    assert.equal(info.isolated, mode !== 'unisolated');
    assert.equal(info.single.mode, expectedMode);
    assert.equal(info.single.result, 1001000);
    assert.equal(info.runs.length, 32);
    for (const [i, run] of info.runs.entries()) {
        const token = i + 1;
        const cancelled = threaded && i % 3 === 1;
        assert.equal(run.mode, expectedMode);
        assert.equal(run.result, cancelled ? -1 : 1001000);
        if (!threaded) {
            assert.equal(run.reason, mode === 'denied' ? 'worker setup failed' : 'isolation unavailable');
            continue;
        }
        assert.equal(run.caller.token, token);
        assert.equal(run.peer.token, token);
        assert(run.caller.slot < run.caller.top && run.caller.top < run.peer.slot);
        assert.deepEqual(run.state, cancelled
            ? [500500, 1000, 0, 1000, 2, (token << 3) | 5, 1, 0]
            : [1001000, 1000, 1000, 1000, 1, (token << 3) | 4, 0, 0]);
    }
    assert.equal(info.error, threaded ? 'caller worker failed' : 'Peer cancellation requires workers');
    if (threaded) {
        assert(info.ticks > 0);
        assert.equal(created, 6); // One pair each for single, batch and stale submission.
    }
    for (let i = 0; i < 100 && page.workers().length; ++i) await delay(20);
    assert.equal(page.workers().length, 0);
    console.log(mode, expectedMode, '32 jobs,', info.ticks, 'page ticks, no live workers');
}

let browser;
try {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    browser = await launch({executablePath, headless: 'shell', protocolTimeout: 45000,
        args: ['--disable-gpu', '--disable-background-networking',
               '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', ...args]});
    console.log(await browser.version());
    for (const mode of modes) {
        const page = await browser.newPage();
        await verify(page, mode);
        await page.close();
    }
} finally {
    server.close();
    await browser?.close();
}
