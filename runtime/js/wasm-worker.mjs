import {decodeOutput, instantiate} from './wasm-runtime.mjs';
self.onmessage = async ({data}) => {
  try {
    const {bytes,manifest,name,args=[],input=''}=data;
    const spec=manifest[name];
    if (!spec) throw new Error(`Unknown export ${name}`);
    const encoder=new TextEncoder();
    const stdin=encoder.encode(input);
    let offset=0, written=0;
    const output=new Uint8Array(65536);
    function append(raw) {
      if (raw.length > output.length-written) throw new Error('Output limit exceeded');
      output.set(raw,written);
      written+=raw.length;
      return 0;
    }
    const instance=await instantiate(bytes, text=>append(encoder.encode(text)), {
      read(target) { const n=Math.min(target.length,stdin.length-offset);target.set(stdin.subarray(offset,offset+n));offset+=n;return n; },
      write: append,
      error: append,
      // No io.files: the browser has no file system, so core.fs fails with
      // "the host gives the program no file access" (HOST-ABI.md).
    });
    const values=args.map((a,i)=>['i64','u64','usize'].includes(spec.params[i])?BigInt(a):Number(a));
    if(values.length!==spec.params.length)throw new Error(`Expected ${spec.params.length} arguments`);
    let result=instance.exports[spec.symbol](...values);
    if (['u64','usize'].includes(spec.return)) result=BigInt.asUintN(64,result);
    else if (spec.return==='u32') result=result>>>0;
    const stdoutBytes=output.slice(0,written);
    const stdout=decodeOutput(stdoutBytes);
    self.postMessage({ok:true,stdout,stdoutBytes,result:typeof result==='bigint'?String(result):result});
  } catch(e) {self.postMessage({ok:false,error:e.message});}
};
