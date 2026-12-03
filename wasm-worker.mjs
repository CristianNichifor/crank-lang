import {instantiate} from './wasm-runtime.mjs';
self.onmessage = async ({data}) => {
  try {
    const {bytes,manifest,name,args=[],input=''}=data;
    const spec=manifest[name];
    if (!spec) throw new Error(`Unknown export ${name}`);
    let stdout='', offset=0;
    const stdin=new TextEncoder().encode(input);
    const instance=await instantiate(bytes, text=>{stdout+=text; if(stdout.length>65536)throw new Error('Output limit exceeded');}, {
      read(target) { const n=Math.min(target.length,stdin.length-offset);target.set(stdin.subarray(offset,offset+n));offset+=n;return n; },
      write(raw) {stdout+=new TextDecoder().decode(raw);return 0;},
    });
    const values=args.map((a,i)=>['i64','u64','usize'].includes(spec.params[i])?BigInt(a):Number(a));
    if(values.length!==spec.params.length)throw new Error(`Expected ${spec.params.length} arguments`);
    let result=instance.exports[spec.symbol](...values);
    if (['u64','usize'].includes(spec.return)) result=BigInt.asUintN(64,result);
    else if (spec.return==='u32') result=result>>>0;
    self.postMessage({ok:true,stdout,result:typeof result==='bigint'?String(result):result});
  } catch(e) {self.postMessage({ok:false,error:e.message});}
};
