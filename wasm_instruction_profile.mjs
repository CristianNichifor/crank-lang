// Runs one export for each round count and prints the block counters after every call.
import {readFileSync} from 'node:fs';
import {instantiate} from './wasm-runtime.mjs';
const [filename,symbol,blocksText,functionsText,...roundsText]=process.argv.slice(2);
const blocks=Number(blocksText), functions=functionsText ? functionsText.split(',') : [];
const guest=await instantiate(new WebAssembly.Module(readFileSync(filename)),()=>{},{
  read(){throw new Error('Profiled workload must not read input');},
  write(){throw new Error('Profiled workload must not write bytes');}
});
const invoke=guest.exports[symbol];
if (typeof invoke!=='function') throw new Error('Missing profiled export');
const read=(prefix,keys)=>keys.map(key=>guest.exports[prefix+key].value);
const blockKeys=Array.from({length:blocks},(_,i)=>i), records=[];
for (const text of roundsText) {
  const before=[read('__profile_block_',blockKeys),read('__profile_copy_bytes_',functions),read('__profile_fill_bytes_',functions)];
  const value=BigInt.asUintN(64,BigInt(invoke(BigInt(text))));
  const after=[read('__profile_block_',blockKeys),read('__profile_copy_bytes_',functions),read('__profile_fill_bytes_',functions)];
  records.push({rounds:Number(text),value:String(value),
    blocks:after[0].map((count,i)=>String(count-before[0][i])),
    copy_bytes:after[1].map((count,i)=>String(count-before[1][i])),
    fill_bytes:after[2].map((count,i)=>String(count-before[2][i]))});
}
console.log(JSON.stringify(records));
