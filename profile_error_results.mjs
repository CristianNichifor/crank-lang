// Exploratory sampling/counters only. No wall-clock benchmark measurements.
import { readFileSync, writeFileSync } from 'node:fs';
import { Session } from 'node:inspector/promises';
const [binary, inputFile, expectedFile, adapter, profileFile] = process.argv.slice(2);
const { instantiate } = await import(adapter);
const input = readFileSync(inputFile);
const expected = JSON.parse(readFileSync(expectedFile, 'utf8'));
const bytes = readFileSync(binary);
let cursor, output;
const instance = await instantiate(new WebAssembly.Module(bytes), text => output.push(Buffer.from(text)), {
  read(target) {
    const n = Math.min(input.length - cursor, target.length);
    target.set(input.subarray(cursor, cursor + n));
    cursor += n;
    return n;
  },
  write(view) { output.push(Buffer.from(view)); return 0; },
});
const session = new Session();
if (profileFile) {
  session.connect();
  await session.post('Profiler.enable');
  await session.post('Profiler.setSamplingInterval', { interval: 200 });
  await session.post('Profiler.start');
}
const runs = profileFile ? 8 : 1;
for (let run = 0; run < runs; run++) {
  cursor = 0;
  output = [];
  const status = instance.exports.uni_run();
  if (status !== expected.expected_status || cursor !== input.length ||
      !Buffer.concat(output).equals(Buffer.from(expected.expected_stdout))) {
    throw new Error('guest status, input consumption or emitted bytes differ from workload oracle');
  }
}
if (profileFile) {
  const { profile } = await session.post('Profiler.stop');
  session.disconnect();
  writeFileSync(profileFile, JSON.stringify(profile));
}
const counters = {};
for (const [name, value] of Object.entries(instance.exports)) {
  if (name.startsWith('profile.')) counters[name] = Number(value.value);
}
console.log(JSON.stringify({ runs, counters }));
