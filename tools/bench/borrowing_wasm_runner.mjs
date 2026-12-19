// Every warmup and call is checked. Verification never consults a clock.
import {readFileSync} from 'node:fs';
import {instantiate, nodeRandomFill} from '../../runtime/js/wasm-runtime.mjs';
const [filename,symbol,roundsText,warmupsText,callsText,timedText,expectedText] = process.argv.slice(2);
const rounds=BigInt(roundsText), warmups=Number(warmupsText), calls=Number(callsText);
const timed=timedText==='1', expected=BigInt(expectedText);
if (!Number.isSafeInteger(warmups) || !Number.isSafeInteger(calls) || warmups<0 || calls<1)
  throw new Error('Invalid borrowing call count');
const binary=readFileSync(filename), output=[];
const tick=timed ? ()=>performance.now() : null;
const before=tick?.();
const module=new WebAssembly.Module(binary);
const compiled=tick?.();
let reads=0;
const guest=await instantiate(module,text=>output.push(text),{
  randomFill: nodeRandomFill,
  read(){reads++;throw new Error('Borrowing workload must not read stdin');},
  write(){throw new Error('Borrowing workload has unexpected byte output');}
});
const ready=tick?.();
const invoke=guest.exports[symbol];
if (typeof invoke!=='function') throw new Error('Missing borrowing export');
console.log('BORROW_META '+JSON.stringify({compile_ms:timed?compiled-before:null,
  instantiate_ms:timed?ready-compiled:null,consumed_bytes:0}));
for(let i=0;i<warmups+calls;i++) {
  output.length=0;
  const measured=timed && i>=warmups, start=measured ? tick() : null;
  const result=BigInt.asUintN(64,invoke(rounds));
  const finished=measured ? tick() : null;
  if(result!==expected || reads!==0) throw new Error('Borrowing scalar/input mismatch');
  console.log('BORROW_RECORD '+JSON.stringify({call:i,warmup:i<warmups,timed:measured,
    value:String(result),guest_ms:measured?finished-start:null,
    guest_stdout:output.join(''),consumed_bytes:0}));
}
