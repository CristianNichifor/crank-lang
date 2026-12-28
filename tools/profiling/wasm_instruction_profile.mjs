// Runs one export for each round count and prints the block counters after every call.
//   node tools/profiling/wasm_instruction_profile.mjs MODULE SYMBOL BLOCKS FUNCTIONS ROUNDS...
// Main mode runs uni_run once with INPUT on stdin, through RUNTIME (default:
// the sibling wasm-runtime.mjs), and prints status, output and counters:
//   node tools/profiling/wasm_instruction_profile.mjs --main RUNTIME MODULE INPUT BLOCKS FUNCTIONS [--args ARG...]
// With --args the program gets these arguments and the files of the working
// directory, through the wasm-node-files.mjs beside RUNTIME.
import {readFileSync} from 'node:fs';
import {fileURLToPath, pathToFileURL} from 'node:url';
const argv=process.argv.slice(2);
const mainMode=argv[0]==='--main';
const runtimePath=mainMode && argv[1] ? argv[1] : fileURLToPath(new URL('../../runtime/js/wasm-runtime.mjs', import.meta.url));
const {instantiate, nodeRandomFill}=await import(pathToFileURL(runtimePath).href);
const read=(guest,prefix,keys)=>keys.map(key=>guest.exports[prefix+key].value);
const counters=(guest,blocks,functions)=>[read(guest,'__profile_block_',Array.from({length:blocks},(_,i)=>i)),
  read(guest,'__profile_copy_bytes_',functions),read(guest,'__profile_fill_bytes_',functions)];
if (mainMode) {
  const [, , filename, inputFile, blocksText, functionsText, more, ...words]=argv;
  const errors=[];
  const hosted=more==='--args' ? {args:words, error(bytes){errors.push(Buffer.from(bytes));return 0;},
    files:(await import(new URL('./wasm-node-files.mjs', pathToFileURL(runtimePath)).href)).nodeFiles} : {};
  const input=inputFile ? readFileSync(inputFile) : Buffer.alloc(0);
  const functions=functionsText ? functionsText.split(',') : [];
  let offset=0;
  const output=[];
  const guest=await instantiate(new WebAssembly.Module(readFileSync(filename)),text=>{output.push(Buffer.from(text));},{
    randomFill: nodeRandomFill,
    read(target){const n=Math.min(input.length-offset,target.length);
      target.set(input.subarray(offset,offset+n)); offset+=n; return n;},
    write(bytes){output.push(Buffer.from(bytes)); return 0;},
    ...hosted
  });
  const run=guest.exports.uni_run;
  if (typeof run!=='function') throw new Error('Module has no uni_run export (no main)');
  const status=run();
  const [blocks,copy,fill]=counters(guest,Number(blocksText),functions);
  console.log(JSON.stringify({status,stdout:Buffer.concat(output).toString('base64'),consumed:offset,
    stderr:Buffer.concat(errors).toString('base64'),blocks:blocks.map(String),copy_bytes:copy.map(String),fill_bytes:fill.map(String)}));
} else {
  const [filename,symbol,blocksText,functionsText,...roundsText]=argv;
  const blocks=Number(blocksText), functions=functionsText ? functionsText.split(',') : [];
  const guest=await instantiate(new WebAssembly.Module(readFileSync(filename)),()=>{},{
    randomFill: nodeRandomFill,
    read(){throw new Error('Profiled workload must not read input');},
    write(){throw new Error('Profiled workload must not write bytes');}
  });
  const invoke=guest.exports[symbol];
  if (typeof invoke!=='function') throw new Error('Missing profiled export');
  const records=[];
  for (const text of roundsText) {
    const before=counters(guest,blocks,functions);
    const value=BigInt.asUintN(64,BigInt(invoke(BigInt(text))));
    const after=counters(guest,blocks,functions);
    records.push({rounds:Number(text),value:String(value),
      blocks:after[0].map((count,i)=>String(count-before[0][i])),
      copy_bytes:after[1].map((count,i)=>String(count-before[1][i])),
      fill_bytes:after[2].map((count,i)=>String(count-before[2][i]))});
  }
  console.log(JSON.stringify(records));
}
