import {readFileSync,writeFileSync} from 'node:fs';
const dir=process.argv[2];
const {instantiate}=await import(process.argv[3]);
const input=readFileSync(dir+'/input.bin');const expected=JSON.parse(readFileSync(dir+'/expected.json'));
let offset=0,output=[];
const instance=await instantiate(readFileSync(dir+'/counted.wasm'),text=>output.push(Buffer.from(text)),{
 read(target){const n=Math.min(input.length-offset,target.length);target.set(input.subarray(offset,offset+n));offset+=n;return n},
 write(bytes){output.push(Buffer.from(bytes));return 0}
});
function counters(){return Object.fromEntries(Object.entries(instance.exports).filter(([n,v])=>n.startsWith('profile.')).map(([n,v])=>[n,Number(v.value)]))}
let before={};
for(let run=0;run<4;run++){
 if(run===3)before=counters();
 offset=0;output=[];
 const status=instance.exports.uni_run();
 if(status!==expected.status||offset!==input.length||Buffer.concat(output).toString()!==expected.stdout)throw new Error('oracle mismatch run '+run);
}
const after=counters();const delta=Object.fromEntries(Object.entries(after).map(([k,v])=>[k,v-(before[k]??0)]));
writeFileSync(dir+'/warmed-counts.json',JSON.stringify({checked_runs:4,warmups:3,counts:delta},null,2));
console.log('four checked same-instance invocations; counters record fourth only');
