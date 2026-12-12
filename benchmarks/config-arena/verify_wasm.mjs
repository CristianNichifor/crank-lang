// Correctness-only runner: deliberately contains no performance clocks.
import {readFile} from 'node:fs/promises';
import {instantiate} from '../../runtime/js/wasm-runtime.mjs';
const [filename,repeatsText]=process.argv.slice(2);
const chunks=[];
for await (const chunk of process.stdin) chunks.push(chunk);
const input=Buffer.concat(chunks);
let offset=0,output=[];
const guest=await instantiate(await readFile(filename),text=>output.push(Buffer.from(text)),{
  read(target){const n=Math.min(target.length,input.length-offset);target.set(input.subarray(offset,offset+n));offset+=n;return n;},
  write(bytes){output.push(Buffer.from(bytes));return 0;}
});
const results=[];
for(let i=0;i<Number(repeatsText);i++){
  offset=0;output=[];
  const status=Number(guest.exports.uni_run());
  results.push({status,stdout_base64:Buffer.concat(output).toString('base64'),consumed_bytes:offset});
}
process.stdout.write(JSON.stringify(results));
