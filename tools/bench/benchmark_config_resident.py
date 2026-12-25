"""Benchmark-only typed resident-input parser adapter and untimed verification.

The _build entry runs before importing shared helpers, so archived compiler
imports cannot accidentally resolve to the candidate compiler in this process.
"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import random
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "benchmarks/config-arena/resident.crk"
PARSER_IMPORT = 'import "core:config" as config_arena'
FIELDS = ("status", "diagnostic", "start", "end", "entries", "section_bytes", "key_bytes", "value_bytes", "digest")
BUDGET = 67108864
RUNNER = "resident_runner.exe" if sys.platform == "win32" else "resident_runner"
BASELINE = "638735c697dded21749cacbb80c22fe10c332760"


def adapter_source(emitter):
    from crank_lang.backends.shared.backend_layouts import Struct, Pointer, Scalar
    from crank_lang.frontend.frontend import Ty
    from crank_lang.semantics.ownership import owns
    fn = emitter.ir.functions["resident_evaluate"]
    outcome_type = fn.attrs["return"]
    assert outcome_type.name == "error"
    report = outcome_type.elem
    parameters = fn.attrs["params"]
    assert [p.attrs["type"] for p in parameters] == [Ty("slice", Ty("u8")), Ty("usize")]
    assert not owns(report, emitter.ir.records)
    declaration = emitter.ir.records[report.name]
    assert tuple(field.value for field in declaration.children) == FIELDS
    expected_types = [Ty("i32"), Ty("i32"), *[Ty("usize")] * 6, Ty("u32")]
    assert [field.attrs["type"] for field in declaration.children] == expected_types
    representation = emitter.layouts.representation(report)
    assert isinstance(representation, Struct)
    members = {field.value: shape.name for field, shape in zip(declaration.children, representation.fields)}
    slice_type = parameters[0].attrs["type"]
    slice_rep = emitter.layouts.representation(slice_type)
    assert isinstance(slice_rep, Struct) and len(slice_rep.fields) == 2
    assert isinstance(slice_rep.fields[0].representation, Pointer)
    assert slice_rep.fields[0].representation.pointee == Ty("u8")
    assert isinstance(slice_rep.fields[1].representation, Scalar)
    assert slice_rep.fields[1].representation.ctype == "uni_u64"
    symbol, c_report, c_slice = emitter.function_symbols[fn.value], emitter.ctype(report), emitter.ctype(slice_type)
    c_outcome = emitter.ctype(outcome_type)
    outcome_rep = emitter.layouts.representation(outcome_type)
    assert isinstance(outcome_rep, Struct)
    assert tuple(field.name for field in outcome_rep.fields) == ("failed","value")
    failed, value = [field.name for field in outcome_rep.fields]
    codes = {variant.attrs["message"]: code for code, variant in enumerate(emitter.ir.records[outcome_type.size.name].children, 1)}
    data_field, length_field = [field.name for field in slice_rep.fields]
    getters = "\n".join(f"case {i}: return resident_result.{members[name]};" for i, name in enumerate(FIELDS))
    assertions = []
    for ty in (report, slice_type, outcome_type):
        layout = emitter.layouts.layout(ty, "native64")
        assertions.append(f'_Static_assert(sizeof({emitter.ctype(ty)})=={layout.size}, "resident adapter size");')
        assertions.append(f'_Static_assert(_Alignof({emitter.ctype(ty)})=={layout.alignment}, "resident adapter alignment");')
    printer = ','.join('\\"' + name + '\\":%llu' for name in FIELDS)
    values = ','.join(f"(unsigned long long)resident_field({i})" for i in range(len(FIELDS)))
    source = f'''
#include <time.h>
#include <errno.h>
{chr(10).join(assertions)}
static uni_u8 *resident_bytes;
static uni_u64 resident_length, resident_budget;
static {c_report} resident_result;
static void resident_capture({c_outcome} outcome) {{
    if(!outcome.{failed}) {{resident_result=outcome.{value}; return;}}
    resident_result=({c_report}){{0}};
    resident_result.{members['status']}=1;
    if(outcome.{failed}=={codes["allocation failed"]}) resident_result.{members['diagnostic']}=5;
    else if(outcome.{failed}=={codes["invalid arena size"]}) resident_result.{members['diagnostic']}=6;
    else {{fputs("unexpected resident operational error\\n",stderr); abort();}}
}}
void resident_set_input(uni_u8 *bytes, uni_u64 length, uni_u64 budget) {{
    resident_bytes=bytes; resident_length=length; resident_budget=budget;
}}
uni_i32 resident_run(void) {{
    {c_slice} input={{.{data_field}=resident_bytes,.{length_field}=resident_length}};
    resident_capture({symbol}(input,resident_budget));
    return resident_result.{members['status']};
}}
uni_u64 resident_field(uni_u32 field) {{switch(field) {{{getters} default: abort();}}}}
uni_u64 resident_live(void) {{return uni_live_allocations;}}
static uni_u64 number(const char *text) {{
    char *end; errno=0; if(!*text || *text=='-') abort();
    uni_u64 value=strtoull(text,&end,10); if(errno || *end) abort(); return value;
}}
int main(int argc,char **argv) {{
    if(argc!={6 + len(FIELDS)}) return 64;
#ifdef _MSC_VER
    FILE *file=NULL;
    if(fopen_s(&file,argv[1],"rb")) return 65;
#else
    FILE *file=fopen(argv[1],"rb"); if(!file) return 65;
#endif
    if(fseek(file,0,SEEK_END)) return 65; long size=ftell(file); if(size<0) return 65;
    rewind(file); uni_u8 *input=malloc(size ? (size_t)size : 1); if(!input) return 66;
    if(fread(input,1,(size_t)size,file)!=(size_t)size || fclose(file)) return 65;
    uni_u64 budget=number(argv[2]), warmups=number(argv[3]), calls=number(argv[4]);
    int timed=(int)number(argv[5]); if(timed>1 || !calls) return 64;
    uni_u64 expected[{len(FIELDS)}]; for(int i=0;i<{len(FIELDS)};++i) expected[i]=number(argv[6+i]);
    resident_set_input(input,(uni_u64)size,budget);
    {c_slice} view={{.{data_field}=resident_bytes,.{length_field}=resident_length}};
    for(uni_u64 call=0;call<warmups+calls;++call) {{
        int measured=timed && call>=warmups;
#ifdef _WIN32
        uni_u64 start=measured ? uni_monotonic_ns() : 0;
#else
        struct timespec start,finish;
        if(measured && clock_gettime(CLOCK_MONOTONIC,&start)) return 67;
#endif
        {c_outcome} outcome={symbol}(view,resident_budget);
#ifdef _WIN32
        uni_u64 ns=measured ? (uni_u64)uni_monotonic_ns()-start : 0;
#else
        if(measured && clock_gettime(CLOCK_MONOTONIC,&finish)) return 67;
        uni_u64 ns=measured ? (uni_u64)((finish.tv_sec-start.tv_sec)*1000000000LL+finish.tv_nsec-start.tv_nsec) : 0;
#endif
        resident_capture(outcome);
        int status=resident_result.{members['status']};
        if((uni_u64)status!=expected[0] || resident_live()) return 68;
        for(int i=0;i<{len(FIELDS)};++i) if(resident_field(i)!=expected[i]) return 68;
        printf("{{\\"call\\":%llu,\\"warmup\\":%s,\\"timed\\":%s,\\"elapsed_ns\\":%llu,{printer},\\"live\\":%llu}}\\n",
               (unsigned long long)call,call<warmups ? "true":"false",measured ? "true":"false",
               (unsigned long long)ns,{values},(unsigned long long)resident_live());
    }}
    free(input); return 0;
}}
'''
    return source, {"function": symbol, "report_type": c_report, "slice_type": c_slice,
                    "fields": members, "report_layout": emitter.layouts.layout(report, "native64").dump(),
                    "slice_layout": emitter.layouts.layout(slice_type, "native64").dump()}


def wrapper_for(snapshot, wrapper, output):
    """The wrapper with the import this snapshot needs: the parser was core:config_arena before it was core:config."""
    if not (snapshot / "core/config_arena.crk").exists(): return wrapper
    text = wrapper.read_text()
    if text.count(PARSER_IMPORT) != 1: raise ValueError("the wrapper does not import the parser once")
    output.mkdir(parents=True, exist_ok=True)
    older = output / "resident_older.crk"
    older.write_text(text.replace(PARSER_IMPORT, 'import "core:config_arena"'))
    return older


def build_variant(snapshot, wrapper, output, lto):
    sys.path.insert(0, str(snapshot))
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.frontend.modules import compile_path
    from crank_lang.backends.c.native_build import build_objects, lto_link_options
    _, checker, errors, _ = compile_path(wrapper_for(snapshot, wrapper, output))
    if errors: raise RuntimeError([error.message for error in errors])
    emitter = CBackend(checker)
    # The adapter replaces the entry unit after generation, so the function it
    # calls must stay visible outside its own unit.
    emitter.native_shared_functions = {"resident_evaluate"}
    source, _ = emitter.generate()
    adapter, abi = adapter_source(emitter)
    # Old snapshots declare every shared function in the header; newer ones per unit.
    emitter.native_entry = getattr(emitter, "declare_shared_for", lambda text: "")(adapter) + adapter
    output.mkdir(parents=True, exist_ok=True)
    (output / "module.c").write_text(source)
    (output / "resident_adapter.c").write_text(adapter)
    compiler = shutil.which("clang")
    command = [compiler, "-std=c11", "-O2", "-g", "-D_POSIX_C_SOURCE=200809L", "-ffp-contract=off",
               "-fno-fast-math", "-Wall", "-Werror", "-Wno-unused-variable", "-Wno-unused-function"]
    if lto != "none": command.append("-flto=" + lto)
    link_options = lto_link_options(lto)
    # Keep Linux snapshot builds compatible with compilers predating host_target.
    windows = sys.platform == "win32"
    if windows and not link_options:
        from crank_lang.backends.c.native_build import COFF
        link_options = COFF.link_options()
    objects = build_objects(emitter, output, command, link_options=link_options)
    commands = []
    for shared, name in ((False, RUNNER), (True, "resident.so")):
        options = ["-shared"] if shared else []
        if windows and shared:
            options += ["-Wl,/noimplib", *(f"-Wl,/export:resident_{fn}" for fn in ("set_input", "run", "field", "live"))]
        if not windows: options.append("-lm")
        link = [*command, *link_options, *map(str, objects), *options, "-o", str(output / name)]
        subprocess.run(link, check=True, capture_output=True, timeout=120)
        commands.append(link)
    (output / "build.json").write_text(json.dumps({"abi": abi, "commands": commands,
                       "snapshot": str(snapshot), "wrapper": str(wrapper), "lto": lto}, indent=2) + "\n")


if __name__ == "__main__" and len(sys.argv)>1 and sys.argv[1] == "_build":
    try:
        build_variant(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]), sys.argv[5])
    except subprocess.CalledProcessError as error:
        stderr = error.stderr or b""
        sys.stderr.buffer.write(stderr.encode() if isinstance(stderr, str) else stderr)
        raise SystemExit(error.returncode)
    raise SystemExit(0)

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_config_arena as arena
from tools.bench import benchmark_optimizations as controlled
from tools.bench.benchmark_borrowing import host_snapshot


def build_command(snapshot, wrapper, output, lto="none"):
    if lto not in {"none", "full"}: raise ValueError("resident comparison supports none or full")
    return [sys.executable, str(Path(__file__).resolve()), "_build", str(snapshot), str(wrapper), str(output), lto]


def expected_report(expected):
    status, stdout = expected
    result = dict.fromkeys(FIELDS, 0)
    result["status"] = status
    if status == 0:
        values = re.fullmatch(rb"entries (\d+) section-bytes (\d+) key-bytes (\d+) value-bytes (\d+) digest (\d+)\n", stdout)
        if values is None: raise ValueError("unrecognized successful report")
        result.update(zip(FIELDS[4:], map(int, values.groups())))
    else:
        diagnostic = re.fullmatch(rb"error (invalid-utf8|syntax|invalid-escape|duplicate-key) bytes (\d+) (\d+)\n", stdout)
        if diagnostic:
            result.update(diagnostic={b"invalid-utf8":1,b"syntax":2,b"invalid-escape":3,b"duplicate-key":4}[diagnostic[1]],
                          start=int(diagnostic[2]),end=int(diagnostic[3]))
        elif stdout in (b"allocation failed\n", b"invalid arena size\n"):
            result["diagnostic"] = 5 if stdout.startswith(b"allocation") else 6
        else: raise ValueError("unrecognized failure report")
    return result


class ResidentLibrary:
    def __init__(self, output):
        self.library = ctypes.CDLL(str(Path(output) / "resident.so"))
        self.library.resident_set_input.argtypes = [ctypes.POINTER(ctypes.c_ubyte),ctypes.c_uint64,ctypes.c_uint64]
        self.library.resident_set_input.restype = None
        self.library.resident_run.argtypes = []
        self.library.resident_run.restype = ctypes.c_int32
        self.library.resident_field.argtypes = [ctypes.c_uint32]
        self.library.resident_field.restype = ctypes.c_uint64
        self.library.resident_live.argtypes = []
        self.library.resident_live.restype = ctypes.c_uint64
        self.inputs = []

    def close(self):
        if sys.platform == "win32" and self.library is not None:
            from _ctypes import FreeLibrary
            FreeLibrary(self.library._handle)
        self.library = None

    def evaluate(self, wire, budget=BUDGET):
        if not isinstance(wire, bytes) or type(budget) is not int or not 0<=budget<2**64:
            raise ValueError("bytes input and unsigned 64-bit budget required")
        resident = (ctypes.c_ubyte * max(len(wire),1))(*wire)
        self.inputs.append(resident)  # Host ownership lasts for this library's lifetime.
        self.library.resident_set_input(resident,len(wire),budget)
        status = self.library.resident_run()
        report = {name:int(self.library.resident_field(i)) for i,name in enumerate(FIELDS)}
        report["live"] = int(self.library.resident_live())
        if bytes(resident[:len(wire)]) != wire: raise AssertionError("resident input mutated")
        if report["status"] != status or report["live"]: raise AssertionError("resident status/cleanup mismatch")
        return report


def runner_command(output, input_file, expected, *, budget=BUDGET, warmups=3, calls=5, timed=False):
    return [str(Path(output)/RUNNER),str(input_file),str(budget),str(warmups),str(calls),str(int(timed)),
            *[str(expected[name]) for name in FIELDS]]


def checked_runner(command, *, timed=False):
    result = arena.command(command)
    records = [json.loads(line) for line in result.stdout.splitlines()]
    warmups,calls = int(command[3]),int(command[4])
    expected = dict(zip(FIELDS,map(int,command[6:])))
    if len(records) != warmups+calls: raise AssertionError("resident call count mismatch")
    for i,record in enumerate(records):
        if any(record[name]!=expected[name] for name in FIELDS) or record["live"]!=0:
            raise AssertionError("resident oracle mismatch")
        if record["call"]!=i or record["warmup"]!=(i<warmups) or record["timed"]!=(timed and i>=warmups):
            raise AssertionError("resident timing boundary mismatch")
        if not record["timed"] and record["elapsed_ns"]!=0: raise AssertionError("unexpected timer")
    return records


def collect_rss(command):
    from crank_lang.tooling.benchmark_rss import run_with_peak_rss
    if command[5] != "0": raise ValueError("RSS observation must be untimed")
    result = run_with_peak_rss(command,cwd=ROOT,timeout=300)
    if result.returncode or type(result.peak_rss_kib) is not int or result.peak_rss_kib<0:
        raise RuntimeError("checked resident RSS unavailable")
    expected = dict(zip(FIELDS,map(int,command[6:])))
    records = [json.loads(line) for line in result.stdout.splitlines()]
    if len(records)!=int(command[3])+int(command[4]) or any(
        any(record[name]!=expected[name] for name in FIELDS) or record["live"] or record["timed"] or record["elapsed_ns"]
        for record in records): raise AssertionError("resident RSS oracle mismatch")
    return {"peak_rss_kib":result.peak_rss_kib,"scope":"whole native resident-runner process, not live parser heap",
            "records":records,"command":command}


def verify_library(output):
    library = ResidentLibrary(output)
    try:
        return verify_loaded_library(library)
    finally:
        library.close()


def verify_loaded_library(library):
    cases = arena.verification_cases()
    if len(cases)!=223: raise AssertionError("resident preflight requires all 223 oracle cases")
    for wire, expected in cases.items():
        if library.evaluate(wire) != {**expected_report(expected),"live":0}:
            raise AssertionError("resident library oracle mismatch")
    for budget, expected in ((0,(1,b"invalid arena size\n")),(1,(1,b"allocation failed\n")),
                             (BUDGET+1,(1,b"allocation failed\n"))):
        wire=b'a="x"\n'
        if library.evaluate(wire,budget)!={**expected_report(expected),"live":0}:
            raise AssertionError("resident operational-error mismatch")
        if library.evaluate(wire)!={**expected_report(arena.oracle(wire)),"live":0}:
            raise AssertionError("resident recovery mismatch")
    return {"oracle_cases":223,"operational_cases":3,"recovery_cases":3}


def inventory(output):
    return {name:{"sha256":arena.sha((Path(output)/name).read_bytes()),"bytes":(Path(output)/name).stat().st_size}
            for name in (RUNNER,"resident.so","resident_adapter.c","module.c","build.json")}


def paired_jobs(rounds=5,seed=arena.SEED):
    if rounds<3: raise ValueError("at least three paired rounds required")
    rng=random.Random(seed)
    jobs=[]
    for round_id in range(rounds):
        sizes=list(arena.workloads())
        rng.shuffle(sizes)
        for size in sizes:
            variants=["baseline","candidate"]
            rng.shuffle(variants)
            jobs.extend((round_id,size,variant) for variant in variants)
    return jobs


def assert_verified(dest,require_clean=True):
    dest=Path(dest).resolve()
    report=json.loads((dest/"verification.json").read_text())
    if require_clean and report["source_state"]["dirty"]:
        raise AssertionError("resident measurements require clean committed verification")
    if controlled.state()!=report["source_state"]: raise AssertionError("resident source drift")
    tools={name:item.get("invocation",item["path"]) for name,item in report["tools"].items()}
    if controlled.tool_pins(tools)!=report["tools"]: raise AssertionError("resident tool drift")
    for variant in ("baseline","candidate"):
        if inventory(dest/variant)!=report["variants"][variant]["artifacts"]:
            raise AssertionError("resident artifact drift")
        if controlled.pins(dest/"snapshots"/variant)!=report["snapshots"][variant]["sources"]:
            raise AssertionError("resident snapshot drift")
    for record in report["workloads"].values():
        if arena.sha(Path(record["path"]).read_bytes())!=record["sha256"]:
            raise AssertionError("resident input drift")
    if arena.sha(Path(report["wrapper"]["path"]).read_bytes())!=report["wrapper"]["sha256"]:
        raise AssertionError("resident wrapper drift")
    if arena.verification_fingerprint()!=report["oracle_fingerprint"]:
        raise AssertionError("resident oracle drift")
    if arena.sha((dest/"snapshots/baseline.tar").read_bytes())!=report["snapshots"]["baseline"]["archive_sha256"]:
        raise AssertionError("resident archive drift")
    return report


def prepare_and_verify(dest, lto="none", baseline=BASELINE):
    """Prepare immutable comparison inputs/artifacts; do not invoke any timers."""
    dest=Path(dest).resolve()
    if (dest/"snapshots").exists(): raise ValueError("choose a fresh resident output directory")
    before=controlled.state()
    tools={"clang":shutil.which("clang"),"python":sys.executable}
    if lto=="full": tools["ld.lld"]=shutil.which("ld.lld")
    if not all(tools.values()): raise RuntimeError("required native compiler/linker missing")
    tool_pins=controlled.tool_pins(tools)
    dest.mkdir(parents=True,exist_ok=True)
    snapshots=controlled.prepare_snapshots(dest,before,baseline_ref=baseline)
    wrapper=dest/"resident.crk"
    shutil.copy2(WRAPPER,wrapper)
    wrapper_hash=arena.sha(wrapper.read_bytes())
    inputs=dest/"inputs"
    inputs.mkdir()
    workload_records={}
    for size,(wire,expected) in arena.workloads().items():
        path=inputs/(size+".cfg")
        path.write_bytes(wire)
        workload_records[size]={"path":str(path),"sha256":arena.sha(wire),"bytes":len(wire),
                                "expected":expected_report(expected)}
    report={"format":"unified.config-resident-verification.v1","source_state":before,"snapshots":snapshots,
            "wrapper":{"path":str(wrapper),"sha256":wrapper_hash},"tools":tool_pins,"lto":lto,
            "oracle_fingerprint":arena.verification_fingerprint(),"workloads":workload_records,"variants":{},
            "timing_scope":"native resident-input parse + summary + fresh Arena + cleanup; excludes input acquisition/report formatting",
            "rss_required_for_measurement":True,"rss_method":arena.RSS_METHOD,
            "timer_calls_in_verification":0}
    for variant in ("baseline","candidate"):
        output=dest/variant
        command=build_command(dest/"snapshots"/variant,wrapper,output,lto)
        arena.command(command)
        counts=verify_library(output)
        runner_records={}
        for size,record in workload_records.items():
            command_line=runner_command(output,record["path"],record["expected"],warmups=3,calls=3,timed=False)
            runner_records[size]={"command":command_line,"records":checked_runner(command_line)}
        report["variants"][variant]={"build_command":command,"artifacts":inventory(output),
                                     "checks":counts,"runner_checks":runner_records,
                                     "build":json.loads((output/"build.json").read_text())}
    if controlled.state()!=before or controlled.tool_pins(tools)!=tool_pins:
        raise AssertionError("resident source/tool drift")
    for variant in ("baseline","candidate"):
        if controlled.pins(dest/"snapshots"/variant)!=snapshots[variant]["sources"]:
            raise AssertionError("resident archived source drift")
    if arena.sha(wrapper.read_bytes())!=wrapper_hash or arena.verification_fingerprint()!=report["oracle_fingerprint"]:
        raise AssertionError("resident wrapper/oracle drift")
    if arena.sha((dest/"snapshots/baseline.tar").read_bytes())!=snapshots["baseline"]["archive_sha256"]:
        raise AssertionError("resident archive drift")
    report["post_hashes_verified"]=True
    (dest/"verification.json").write_text(json.dumps(report,indent=2)+"\n")
    return report


def _checkpoint(path, report):
    """Publish a complete checkpoint, leaving the previous JSON intact on failure."""
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(mode="w",dir=path.parent,prefix=".resident-partial-",delete=False) as output:
            temporary=Path(output.name)
            output.write(json.dumps(report,indent=2)+"\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _measure(dest, *, _attempt, rounds=5, seed=arena.SEED, warmups=3, calls=5, workloads=None,
            quiet_clearance=False):
    """Measure already verified artifacts; never rebuild either compiler or runner."""
    if not quiet_clearance:
        raise ValueError("measurement requires explicit owner quiet-machine clearance")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    if type(rounds) is not int or not 3 <= rounds <= 30:
        raise ValueError("rounds must be between 3 and 30")
    if type(warmups) is not int or not 0 <= warmups <= 20 or type(calls) is not int or not 1 <= calls <= 100:
        raise ValueError("warmups must be 0..20 and calls must be 1..100")
    dest=Path(dest).resolve()
    if any((dest/name).exists() for name in ("raw.json", "report.md", "measurement.started", "measurement.partial.json")):
        raise ValueError("resident measurement already attempted; choose fresh verified artifacts")
    verification_path=dest/"verification.json"
    digest_before=arena.sha(verification_path.read_bytes())
    before=assert_verified(dest)
    selected=list(before["workloads"]) if workloads is None else list(workloads)
    if not selected or len(set(selected))!=len(selected) or any(size not in before["workloads"] for size in selected):
        raise ValueError("choose distinct verified workloads")
    # An interrupted or rejected attempt cannot silently reuse the same directory.
    with (dest/"measurement.started").open("x") as marker:
        _attempt["owned"]=True
        marker.write("resident paired measurement attempted\n")
    collector=controlled.prepare_rss(dest)
    controlled.check_rss_collector(collector)
    checks_before={variant:verify_library(dest/variant) for variant in ("baseline","candidate")}
    host_before=host_snapshot()
    jobs=[]
    partial={"format":"unified.config-resident-measurement.v1","status":"running",
             "verification_before":before,"verification_sha256_before":digest_before,
             "rounds":rounds,"seed":seed,"warmups":warmups,"calls":calls,
             "workloads":selected,"jobs":jobs,"checks_before":checks_before,
             "host_before":host_before,"host_context_scope":"observational context, not isolation proof",
             "rss_method":{"method":arena.RSS_METHOD,"collector_build":collector}}
    partial_path=dest/"measurement.partial.json"
    _checkpoint(partial_path,partial)
    for round_id,size,variant in paired_jobs(rounds,seed):
        if size not in selected: continue
        record=before["workloads"][size]
        command_line=runner_command(dest/variant,record["path"],record["expected"],
                                    warmups=warmups,calls=calls,timed=True)
        records=checked_runner(command_line,timed=True)
        elapsed=[row["elapsed_ns"] for row in records if row["timed"]]
        if any(type(value) is not int or value<=0 for value in elapsed):
            raise AssertionError("resident elapsed time must be positive integer nanoseconds")
        jobs.append({"round":round_id,"workload":size,"variant":variant,"command":command_line,
                     "records":records,"elapsed_ns":arena.stats(elapsed)})
        _checkpoint(partial_path,partial)
    host_after=host_snapshot()
    partial["host_after"]=host_after
    _checkpoint(partial_path,partial)
    # RSS observes a separate untimed large-input process even for small-only timing.
    large=before["workloads"]["large"]
    rss={variant:collect_rss(runner_command(dest/variant,large["path"],large["expected"],
                         warmups=warmups,calls=calls,timed=False)) for variant in ("baseline","candidate")}
    partial["rss"]=rss
    _checkpoint(partial_path,partial)
    checks_after={variant:verify_library(dest/variant) for variant in ("baseline","candidate")}
    controlled.check_rss_collector(collector)
    after=assert_verified(dest)
    digest_after=arena.sha(verification_path.read_bytes())
    if digest_before!=digest_after or before!=after:
        raise AssertionError("resident verification evidence drift")
    paired={}
    for size in selected:
        matches=[]
        for round_id in range(rounds):
            medians={job["variant"]:job["elapsed_ns"]["median"] for job in jobs
                     if job["round"]==round_id and job["workload"]==size}
            baseline,candidate=medians["baseline"],medians["candidate"]
            matches.append({"round":round_id,"baseline_ns":baseline,"candidate_ns":candidate,
                            "difference_ns":candidate-baseline,"ratio":candidate/baseline})
        paired[size]={"rounds":matches,
                      "difference_ns":arena.stats([pair["difference_ns"] for pair in matches]),
                      "ratio":arena.stats([pair["ratio"] for pair in matches]),
                      **{variant+"_ns":arena.stats([pair[variant+"_ns"] for pair in matches])
                         for variant in ("baseline","candidate")}}
    report={"format":"unified.config-resident-measurement.v1","status":"complete",
            "rounds":rounds,"seed":seed,"warmups":warmups,"calls":calls,"workloads":selected,
            "owner_quiet_clearance":True,"timing_scope":before["timing_scope"],
            "host_before":host_before,"host_after":host_after,
            "host_context_scope":"observational context, not isolation proof",
            "verification_before":before,"verification_after":after,
            "verification_sha256_before":digest_before,"verification_sha256_after":digest_after,
            "checks_before":checks_before,"checks_after":checks_after,"jobs":jobs,"paired":paired,
            "rss_method":{"method":arena.RSS_METHOD,"collector_build":collector},"rss":rss,
            "post_hashes_verified":True}
    text=["# Resident-input paired measurement", "", before["timing_scope"], "",
          "Each round compares per-process medians of checked evaluator calls. Differences are candidate minus baseline; ratios are candidate / baseline. Summaries show median [min, max] across matched rounds.", "",
          "| Workload | Baseline ns | Candidate ns | Difference ns | Ratio |",
          "| --- | ---: | ---: | ---: | ---: |"]
    def display(values):
        return f'{values["median"]:.3f} [{values["min"]:.3f}, {values["max"]:.3f}]'
    for size,summary in paired.items():
        text.append("| "+size+" | "+" | ".join(display(summary[key]) for key in
                    ("baseline_ns","candidate_ns","difference_ns","ratio"))+" |")
    text.extend(["", "Before/after CPU, affinity, load and frequency-policy observations in raw.json provide host context, not isolation proof.", "", "RSS is a separate untimed large-input whole native runner process peak in KiB, including input and runtime storage. It is not live parser heap usage or resident evaluator time.", ""])
    for variant,observation in rss.items():
        text.append(f'- {variant}: {observation["peak_rss_kib"]} KiB')
    text.extend(["", "Raw calls, execution order, matched rounds, commands and before/after source, tool, artifact and verification evidence are retained in raw.json. These measurements do not establish guest-time or CLI process-time gains.", ""])
    with (dest/"raw.json").open("x") as output:
        output.write(json.dumps(report,indent=2)+"\n")
    with (dest/"report.md").open("x") as output:
        output.write("\n".join(text))
    return report


def measure(dest, **options):
    """Retain completed raw jobs and failure details if an attempt aborts."""
    directory=Path(dest).resolve()
    attempt={"owned":False}
    try:
        return _measure(directory,_attempt=attempt,**options)
    except BaseException as error:
        if attempt["owned"] and not (directory/"raw.json").exists():
            try:
                partial=directory/"measurement.partial.json"
                report=json.loads(partial.read_text()) if partial.exists() else {
                    "format":"unified.config-resident-measurement.v1","jobs":[]}
                report.update(status="failed",failure={"type":type(error).__name__,"message":str(error)})
                with (directory/"raw.json").open("x") as output:
                    output.write(json.dumps(report,indent=2)+"\n")
            except (OSError,ValueError) as evidence_error:
                print(f"resident failure evidence unavailable: {evidence_error}",file=sys.stderr)
        raise


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase",choices=("verify","measure"))
    parser.add_argument("--output-dir",type=Path,required=True)
    parser.add_argument("--lto",choices=("none","full"),default="none")
    parser.add_argument("--baseline",default=BASELINE)
    parser.add_argument("--rounds",type=int,default=5)
    parser.add_argument("--seed",type=int,default=arena.SEED)
    parser.add_argument("--warmups",type=int,default=3)
    parser.add_argument("--calls",type=int,default=5)
    parser.add_argument("--workloads",nargs="+",choices=("small","medium","large"))
    parser.add_argument("--quiet-clearance",action="store_true",
                        help="owner confirms the machine is quiet and authorizes timed execution")
    args=parser.parse_args(argv)
    if args.phase=="verify":
        prepare_and_verify(args.output_dir,args.lto,args.baseline)
        print("resident verify: both archived compilers passed 223 oracle cases, operational recovery and untimed repeated workloads")
    else:
        try:
            measure(args.output_dir,rounds=args.rounds,seed=args.seed,warmups=args.warmups,
                    calls=args.calls,workloads=args.workloads,quiet_clearance=args.quiet_clearance)
        except (ValueError,AssertionError,RuntimeError) as error:
            parser.error(str(error))
        print("resident measure: checked paired calls and separate untimed RSS saved in raw.json and report.md")


if __name__=="__main__": main()
