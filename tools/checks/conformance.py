"""Conformance across typed-IR interpretation, native code, and core Wasm."""
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import json
import os
import subprocess
import sys
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification
from crank_lang.interpreter.runtime import Interpreter, Result
from crank_lang.backends.c.backend import build

ROOT=Path(__file__).resolve().parents[2]

# Proven direct-backend coverage must not silently regress into unsupported skips.
DIRECT_REQUIRED = {
    "examples/kernel-allocator-hook.crk", "examples/kernel-arena-reuse.crk",
    "tests/pass/pool.crk", "examples/generational-pool.crk",
    "tests/pass/typed-errors.crk", "tests/pass/typed-errors-stored.crk",
    "tests/pass/catch-binding.crk", "tests/pass/catch-binding-owned.crk",
    "tests/trap/catch-binding-bounds.crk", "tests/pass/catch-read-forms.crk",
    "tests/pass/catch-fall-through.crk", "tests/trap/catch-fall-through-bounds.crk",
    "tests/pass/fail-statement.crk", "tests/trap/fail-statement-bounds.crk",
    "tests/pass/scalar-argument-beside-mut.crk", "tests/trap/scalar-argument-stale-index.crk",
    "tests/trap/scalar-argument-place-first.crk",
    "tests/pass/scalar-argument-swap-and-move.crk", "tests/trap/scalar-argument-swap-end.crk",
    "tests/pass/view-results.crk", "tests/trap/view-results-bounds.crk",
    "tests/pass/view-payloads.crk", "tests/trap/view-payloads-bounds.crk",
    "tests/pass/option-views.crk", "tests/trap/option-views-bounds.crk",
    "tests/pass/syntax-mix-control.crk", "tests/pass/level-report.crk",
    "tests/pass/error-include.crk", "tests/pass/error-include-same-message.crk",
    "tests/pass/error-void-calls.crk", "tests/trap/error-include-bounds.crk", "tests/pass/error-include-diamond.crk",
    "tests/pass/error-memory.crk", "tests/trap/error-memory-bounds.crk",
    "tests/pass/error-data.crk", "tests/pass/error-data-ranges.crk", "tests/pass/error-data-joined.crk",
    "tests/pass/error-data-modules.crk", "tests/pass/error-data-shared.crk", "tests/pass/error-data-tasks.crk", "tests/exit/error-data-main.crk",
    "tests/pass/owned-list-errors.crk", "tests/pass/text-errors.crk", "tests/pass/map-errors.crk", "tests/pass/map-dense.crk",
    "tests/pass/byte-builder-errors.crk", "tests/pass/format-errors.crk",
    "tests/pass/open-constructors.crk", "tests/pass/many-copies.crk",
    "tests/pass/catch-block.crk", "tests/trap/catch-block-overflow.crk",
    "tests/pass/return-void-call.crk", "tests/pass/closure-short-forms.crk",
    "tests/pass/literal-context.crk", "tests/trap/shift-assign-overflow.crk",
    "tests/pass/fail-widens.crk",
    "tests/pass/buffer-growth.crk", "tests/pass/borrowed-map.crk", "tests/trap/buffer-truncate-past-end.crk",
    "tests/pass/small-integers-in-values.crk", "tests/pass/small-integers-in-nested-views.crk",
    "tests/pass/constant-tables-widths.crk", "tests/pass/c-bool-fields.crk", "tests/pass/constant-table-views.crk", "tests/pass/slab-str-elements.crk",
    "tests/pass/string-trigraphs.crk", "tests/pass/view-static-rebind.crk", "tests/pass/view-drop-handler-match.crk",
    "tests/pass/rotate-widths.crk", "tests/trap/return-void-call-overflow.crk",
    "tests/pass/byte-escapes.crk", "tests/trap/byte-escape-overflow.crk",
    "tests/pass/byte-literals.crk", "tests/trap/byte-literal-underflow.crk",
    "tests/pass/number-prefixes.crk", "tests/pass/error-text-view.crk",
    "tests/pass/str-bytes-view-reassign.crk", "tests/pass/text-str-bytes-temporary.crk", "tests/pass/view-of-call-bound.crk",
    "tests/pass/string-literal-bytes.crk", "tests/trap/string-literal-bytes-bounds.crk",
    "tests/pass/string-literal-field.crk", "tests/trap/string-literal-field-bounds.crk",
    "tests/pass/test-try.crk",
    "tests/pass/trait-call-on-ref.crk",
    "tests/pass/index-by-ref.crk",
    "tests/pass/closure-type-inference.crk",
    "tests/pass/closure-short.crk", "tests/pass/closure-short-escaping.crk", "tests/trap/closure-short-overflow.crk",
    "tests/pass/closure-in-places.crk", "tests/trap/closure-in-field.crk", "tests/pass/closure-shadowing-names.crk", "tests/pass/closure-arena-lifetimes.crk",
    "tests/pass/clone-slice.crk",
    "tests/pass/bytes-search.crk", "tests/pass/bytes-find.crk", "tests/pass/bytes-split-once.crk",
    "tests/pass/bytes-move-places.crk", "tests/pass/bytes-copy-within.crk", "tests/trap/bytes-copy-within.crk",
    "tests/pass/sort-by.crk",
    "tests/pass/buffer-swap.crk", "tests/trap/buffer-swap.crk", "tests/pass/sort-unstable-owned.crk",
    "tests/pass/generic-view-records.crk", "tests/trap/generic-view-bounds.crk", "tests/pass/generic-view-results.crk", "tests/pass/view-value-arguments.crk", "tests/pass/error-builtins-views.crk",
    "tests/pass/view-operands.crk", "tests/pass/view-temporaries.crk", "tests/pass/view-defers.crk",
    "tests/pass/assign-element-value.crk", "tests/pass/assign-order.crk",
    "tests/pass/view-redirects.crk", "tests/pass/view-redirect-writable.crk", "tests/pass/task-view-batch.crk",
    "tests/pass/task-shared-arena.crk", "tests/pass/task-wait-lowered.crk",
    "tests/pass/task-drop-output.crk", "tests/pass/task-sharing.crk", "tests/pass/task-executor.crk", "tests/pass/task-lent-places.crk", "tests/pass/task-owner-results.crk",
    "tests/pass/view-catch-fallback.crk",
    "tests/pass/base-collection-imports.crk",
    "tests/pass/graph-analyzer.crk",
    "tests/pass/identity-token.crk", "tests/pass/self-recursion.crk",
    "examples/owning-slices.crk",
    "examples/borrowed-lookup.crk",
    "examples/fallible-views.crk",
    "examples/readonly-views.crk",
    "tests/pass/fixed-region.crk", "tests/pass/key-policy.crk", "tests/pass/allocator-authority.crk",
    "examples/owning-key-policies.crk",
    "examples/arena-buffers.crk", "tests/pass/arena-domains.crk",
    "examples/config-arena-report.crk", "tests/pass/arena-collections.crk", "tests/pass/config-arena.crk",
    "examples/arena-byte-builder.crk",
    "examples/closures-escaping.crk", "examples/closures-escaping-move.crk",
    "examples/closures-escaping-fields.crk", "examples/closures-escaping-nested.crk",
    "examples/closures-escaping-views.crk", "examples/closures-escaping-exhausted.crk",
    "examples/closures-escaping-callbacks.crk", "examples/closures-escaping-owned-callbacks.crk",
    "examples/freestanding-kernel.crk", "examples/bounded-memory.crk",
    "examples/expression-evaluator.crk", "examples/packet-report.crk",
    "tests/pass/private-runtime-names.crk", "tests/pass/format-writer.crk", "tests/pass/format-append.crk",
    "tests/pass/unit-constructor-short.crk", "tests/pass/field-shorthand.crk",
    "tests/pass/implicit-success.crk", "tests/pass/array-repeat.crk", "tests/pass/syntax-mix.crk",
    "examples/direct-scalar.crk", "tests/pass/numeric-boundaries.crk",
    "tests/pass/shift-width.crk", "tests/pass/wide-multiply.crk",
    "tests/pass/literal-shift-effects.crk", "tests/trap/literal-shift-u8-overflow.crk",
    "tests/trap/overflow.crk", "tests/trap/wide-multiply-overflow.crk",
    "examples/direct-aggregates.crk",
    "tests/pass/eager-aggregate-values.crk",
    "tests/pass/mutable-slice-descriptors.crk",
    "tests/pass/native-byte-equality.crk",
    "tests/pass/nested-array-view-return.crk",
    "examples/direct-errors.crk", "tests/pass/error-adaptation.crk",
    "tests/exit/direct-error-main.crk", "tests/exit/direct-error-status.crk",
    "tests/exit/direct-error-nul.crk", "tests/trap/direct-error-overflow.crk",
    "tests/trap/direct-error-bounds.crk", "tests/pass/nested-try.crk",
    "examples/direct-ownership.crk", "examples/record-buffer.crk",
    "tests/pass/buffer-fill-order.crk", "tests/pass/buffer-fill-values.crk",
    "examples/generic-data.crk", "tests/pass/generic-data-ownership.crk",
    "tests/pass/generic-data-values.crk",
    "tests/pass/generic-function-specialization.crk",
    "tests/pass/atomic-cell.crk", "tests/pass/atomic-orderings.crk", "tests/pass/wrapping-add-widths.crk",
    "tests/pass/field-alignment.crk", "tests/pass/field-alignment-heap.crk",
    "examples/generic-functions.crk",
    "examples/borrowed-visitor.crk",
    "tests/pass/borrowed-access-exits.crk",
    "tests/pass/unsafe-plain-block.crk",
    "tests/pass/borrowed-access-origins.crk",
    "tests/pass/borrowed-access-lifetimes.crk",
    "tests/pass/for-in-place-plain.crk",
    "tests/pass/labelled-loops.crk",
    "tests/pass/range-loops.crk", "tests/trap/range-loop-bounds.crk", "tests/exit/range-loop-drop.crk",
    "tests/trap/borrowed-access-index.crk",
    "examples/owning-buffer.crk",
    "examples/owning-buffer-growth.crk",
    "examples/owned-packet-report.crk", "tests/pass/owned-list.crk",
    "tests/pass/owned-field-replace-arena.crk",
    "tests/pass/byte-builder.crk", "examples/byte-builder-join.crk",
    "tests/pass/utf8-validation.crk", "examples/utf8-echo.crk",
    "tests/pass/str-bytes-view.crk", "tests/trap/str-bytes-view-bounds.crk",
    "tests/pass/text-str-bytes.crk",
    "tests/pass/selfhost-lexer.crk",
    "tests/pass/selfhost-parser.crk",
    "tests/pass/config-parser.crk", "examples/config-report.crk", "tests/pass/json.crk",
    "tests/pass/owning-buffer-pop-grow.crk",
    "tests/pass/owning-buffer-construction.crk",
    "tests/pass/owning-buffer-transfer.crk",
    "tests/trap/owning-buffer-uninitialized-index.crk",
    "tests/exit/owning-buffer-push-order.crk",
    "examples/storage-collections.crk",
    "tests/pass/storage-copyable-elements.crk", "tests/pass/storage-legacy-capacity.crk",
    "tests/pass/storage-mut-projection.crk", "tests/pass/storage-deferred-projection.crk",
    "tests/pass/copyable-move.crk", "tests/pass/owned-list-copyable.crk",
    "tests/trap/storage-projection-spare.crk",
    "tests/trap/storage-deferred-projection-shortened.crk",
    "tests/exit/storage-destination-order.crk",
    "tests/pass/storage-legacy-transitions.crk",
    "examples/owning-rows.crk", "tests/pass/storage-owning-enum-elements.crk",
    "tests/pass/storage-nested-containers.crk", "tests/pass/storage-nested-buffers.crk",
    "tests/pass/private-fields.crk", "tests/pass/private-fields-local.crk",
    "tests/pass/record-destructure.crk", "tests/exit/record-destructure-order.crk",
    "tests/exit/record-destructure-once.crk", "tests/pass/qualified-patterns.crk",
    "tests/pass/drop.crk", "tests/pass/drop-fallible-return.crk", "tests/pass/must-consume.crk", "tests/pass/cleanup-exit-order.crk",
    "tests/pass/leaving-branch-moves.crk", "tests/pass/match-left-payload.crk",
    "tests/pass/drop-field-replace.crk", "tests/pass/drop-exactly-once.crk",
    "tests/pass/match-omitted-arguments.crk",
    "tests/pass/variant-fields.crk", "tests/pass/variant-fields-drop.crk", "tests/trap/variant-fields-index.crk",
    "tests/pass/map-set-owning.crk", "tests/pass/option.crk",
    "tests/pass/text.crk", "examples/text-validate.crk",
    "tests/pass/collection-imports.crk",
    "tests/pass/scoped-alias.crk", "examples/scoped-alias.crk",
    "tests/pass/map.crk", "examples/map-words.crk",
    "examples/config-hashed-report.crk",
    "tests/pass/set.crk", "examples/set-words.crk",
    "tests/pass/buffer-replace-swap-remove.crk", "examples/indexed-collections.crk",
    "tests/pass/map-removal.crk", "tests/pass/set-removal.crk",
    "tests/trap/buffer-replace-prefix.crk", "tests/trap/buffer-swap-remove-wide.crk",
    "tests/trap/buffer-swap-remove-empty.crk",
    "tests/pass/buffer-fallback.crk", "tests/pass/condition-cleanup.crk",
    "tests/pass/origins.crk", "tests/pass/ownership.crk",
    "tests/pass/wasm-owner-allocation.crk", "tests/pass/wasm-owner-branches.crk",
    "tests/pass/wasm-owner-exits.crk", "tests/pass/wasm-owner-transfer.crk",
    "tests/trap/direct-index-end.crk", "tests/trap/direct-index-negative.crk",
    "tests/trap/direct-index-wide.crk", "tests/trap/direct-index-empty.crk",
    "examples/buffers.crk", "examples/cli/main.crk", "examples/comptime.crk",
    "examples/direct-capabilities.crk", "examples/enums.crk", "examples/errors.crk",
    "examples/numeric.crk", "examples/semantics.crk", "examples/telemetry.crk",
    "examples/views.crk",
    "tests/pass/argument-cleanup.crk", "tests/pass/comptime.crk",
    "tests/pass/enum-extra.crk", "tests/pass/enums.crk", "tests/pass/evaluation.crk",
    "tests/pass/io-order.crk", "tests/pass/raw-bytes.crk",
    "tests/pass/wasm-capability-scopes.crk", "tests/pass/wasm-host-io.crk",
    "tests/trap/bounds.crk", "tests/trap/cast.crk", "tests/trap/comptime-range.crk",
    "tests/trap/numeric-float-i64-exclusive-upper.crk",
    "tests/trap/numeric-float-infinity-cast.crk", "tests/trap/numeric-float-nan-cast.crk",
    "tests/trap/numeric-float-u64-exclusive-upper.crk",
    "tests/trap/numeric-i32-min-division.crk", "tests/trap/numeric-i64-min-division.crk",
    "tests/trap/numeric-signed-left-shift-overflow.crk",
    "tests/trap/numeric-unsigned-left-shift-overflow.crk",
    "tests/trap/range-negative.crk", "tests/trap/range-past-end.crk",
    "tests/trap/range-reversed.crk", "tests/trap/shift-i32-width.crk",
    "tests/trap/shift-u8-width.crk", "tests/trap/zero-division.crk",
}

def no_core_dump():
    """Save no core dumps of this process and its children: tests trap on purpose."""
    try: import resource
    except ImportError: return  # not a Unix system
    resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))

def command(args, input=b"", timeout=15, env=None, cwd=None):
    return subprocess.run([str(a) for a in args],input=input,capture_output=True,timeout=timeout,
                          preexec_fn=no_core_dump if os.name == "posix" else None,env=env,cwd=cwd)

def checked(path):
    ast,checker,diagnostics,_=compile_path(path)
    if diagnostics:
        d=diagnostics[0]; raise Fault(d.code,d.message,d.token,d.hint)
    return lower(checker)

def unit_test_timeout():
    raw = os.environ.get("UNI_UNIT_TEST_TIMEOUT_SECONDS", "600")
    try:
        seconds = int(raw)
    except ValueError:
        raise ValueError("UNI_UNIT_TEST_TIMEOUT_SECONDS must be an integer from 60 to 3600") from None
    if not 60 <= seconds <= 3600:
        raise ValueError("UNI_UNIT_TEST_TIMEOUT_SECONDS must be an integer from 60 to 3600")
    return seconds

def verify_native_c_import_sanitizers(output):
    """Strict leak-enabled gate; foreign .o bytes remain uninstrumented."""
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.backends.c.native_build import digest_file
    destination = Path(output)
    destination.mkdir(parents=True, exist_ok=True)
    fixture = ROOT / "tests/native-c-interop/cleanup.crk"
    foreign_source = fixture.with_suffix(".c")
    evidence = {"format": "unified.native-c-sanitizers.v1", "commands": [],
                "coverage": "Generated guest and driver instrumented; trusted foreign object uninstrumented",
                "sources": {str(p.relative_to(ROOT)): digest_file(p) for p in (fixture, foreign_source)}}
    def run(args, *, env=None):
        evidence["commands"].append([str(arg) for arg in args])
        result = command(args, timeout=60, env=env)
        if result.returncode:
            raise RuntimeError(result.stderr.decode() or f"Exit status {result.returncode}")
        return result
    try:
        with verification("native"):
            ir = checked(fixture)
        imports = destination / "module.imports.h"
        imports.write_text(CBackend(ir).foreign_header())
        foreign_object = destination / "cleanup.foreign.o"
        run(["clang", "-std=c11", "-g", "-O1", "-fPIC", "-Wall", "-Werror", "-include", imports,
             "-c", foreign_source, "-o", foreign_object])
        evidence["foreign_object"] = {"sha256": digest_file(foreign_object), "instrumented": False}
        with verification("native"):
            build(ir, destination, target="native", native_artifact="exe", foreign_objects=[foreign_object])
        driver = destination / "sanitizer.c"
        driver.write_text('#define main uni_original_main\n#include "module.c"\n#undef main\n'
                          'int main(void) { int status = uni_run(); '
                          'if (uni_live_allocations) return 71; return status; }\n')
        executable = destination / "sanitized"
        run(["clang", "-std=c11", "-g", "-O1", "-fsanitize=address,undefined",
             "-fsanitize-address-use-after-scope", "-fno-omit-frame-pointer",
             driver, foreign_object, "-lm", "-o", executable])
        if digest_file(foreign_object) != evidence["foreign_object"]["sha256"]:
            raise RuntimeError("Foreign sanitizer fixture object changed during build")
        options = {"ASAN_OPTIONS": "detect_leaks=1:detect_stack_use_after_return=1:halt_on_error=1",
                   "UBSAN_OPTIONS": "halt_on_error=1"}
        evidence["environment"] = options
        executed = run([executable], env={**os.environ, **options})
        evidence["execution"] = {"returncode": executed.returncode,
                                 "stdout": executed.stdout.decode(), "stderr": executed.stderr.decode()}
        if executed.stdout or executed.stderr:
            raise RuntimeError(repr(evidence["execution"]))
        result = {"case": "native C imports address/undefined/leak sanitizers (foreign object uninstrumented)",
                  "passed": True, "detail": ""}
    except Exception as error:
        result = {"case": "native C imports sanitizer gate", "passed": False, "detail": str(error)}
    evidence["results"] = [result]
    (destination / "sanitizer.evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
    return [result]


def _corpus_program(path):
    """Corpus guests run as programs in addition to their embedded tests."""
    ir = checked(path)
    if "main" not in ir.functions:
        raise ValueError(f"{path}: corpus fixture requires fn main() even when it contains tests")
    return ir


def _corpus_test_names(path):
    """The embedded tests of one corpus program, compiled to find them."""
    return [test.attrs.get("test_name", str(test)) for test in _corpus_program(path).tests]


def corpus_inventory(root=ROOT, jobs=1):
    """Plan corpus fixture and operation identities without running guests; jobs processes compile the programs."""
    reject_paths=[*sorted((root/"examples"/"invalid").glob("*.crk")),
                  *sorted((root/"tests"/"reject").rglob("main.crk")),
                  *sorted((root/"tests"/"reject").glob("*.crk"))]
    paths=[*sorted((root/"examples").glob("*.crk")),*sorted((root/"tests"/"pass").glob("*.crk")),
           *sorted((root/"tests"/"exit").glob("*.crk")),root/"examples"/"cli"/"main.crk"]
    trap_paths=sorted((root/"tests"/"trap").glob("*.crk"))
    tasks=["corpus:native-c-import-sanitizers"]
    tasks += ["corpus:reject:"+str(path.relative_to(root)) for path in reject_paths]
    operations=[]
    programs=[*paths, *trap_paths]
    if jobs > 1:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            test_names=list(pool.map(_corpus_test_names, programs, chunksize=8))
    else:
        test_names=map(_corpus_test_names, programs)
    for path, names in zip(programs, test_names, strict=True):
        label=str(path.relative_to(root)); kind="trap" if path in trap_paths else "positive"
        tasks.append(f"corpus:{kind}:{label}")
        operations.extend([f"corpus:{kind}:{label}:direct:{mode}" for mode in ("debug", "release")])
        if kind == "positive":
            operations.extend([f"corpus:{kind}:{label}:main:{mode}" for mode in ("debug", "release")])
            operations.append(f"corpus:{kind}:{label}:sanitizer")
            for ordinal, name in enumerate(names):
                operations.extend(f"corpus:{kind}:{label}:embedded:{ordinal}:{name}:{mode}" for mode in ("debug", "release"))
        else:
            operations.extend([f"corpus:{kind}:{label}:runtime:{mode}" for mode in ("debug", "release")])
    tasks.append("corpus:direct-required-coverage")
    return {"tasks":tasks, "operations":operations}


def corpus_shard_inventory(root, shard_index, shard_count):
    """Return the deterministic fixture partition used by corpus shards."""
    if (type(shard_index) is not int or type(shard_count) is not int
            or shard_count < 1 or not 0 <= shard_index < shard_count):
        raise ValueError("invalid corpus shard identity")
    reject_paths=[*sorted((root/"examples"/"invalid").glob("*.crk")),
                  *sorted((root/"tests"/"reject").rglob("main.crk")),
                  *sorted((root/"tests"/"reject").glob("*.crk"))]
    paths=[*sorted((root/"examples").glob("*.crk")),*sorted((root/"tests"/"pass").glob("*.crk")),
           *sorted((root/"tests"/"exit").glob("*.crk")),root/"examples"/"cli"/"main.crk"]
    trap_paths=sorted((root/"tests"/"trap").glob("*.crk"))
    fixture_paths=[*reject_paths,*paths,*trap_paths]
    fixture_labels=sorted({str(path.relative_to(root)) for path in fixture_paths})
    owner={label:ordinal % shard_count for ordinal,label in enumerate(fixture_labels)}
    tasks=["corpus:native-c-import-sanitizers"] if shard_index == 0 else []
    tasks.extend("corpus:reject:"+str(path.relative_to(root)) for path in reject_paths
                 if owner[str(path.relative_to(root))] == shard_index)
    operations=[]
    for path in [*paths,*trap_paths]:
        label=str(path.relative_to(root))
        if owner[label] != shard_index:
            continue
        ir=_corpus_program(path)
        kind="trap" if path in trap_paths else "positive"
        tasks.append(f"corpus:{kind}:{label}")
        operations.extend([f"corpus:{kind}:{label}:direct:{mode}" for mode in ("debug","release")])
        if kind == "positive":
            operations.extend([f"corpus:{kind}:{label}:main:{mode}" for mode in ("debug","release")])
            operations.append(f"corpus:{kind}:{label}:sanitizer")
            for ordinal,test in enumerate(ir.tests):
                name=test.attrs.get("test_name",str(test))
                operations.extend(f"corpus:{kind}:{label}:embedded:{ordinal}:{name}:{mode}"
                                  for mode in ("debug","release"))
        else:
            operations.extend([f"corpus:{kind}:{label}:runtime:{mode}" for mode in ("debug","release")])
    if shard_index == 0:
        tasks.append("corpus:direct-required-coverage")
    return {"tasks":tasks,"operations":operations}


def _partition_corpus_inventory(inventory, shard_index, shard_count):
    if (type(shard_index) is not int or type(shard_count) is not int
            or shard_count < 1 or not 0 <= shard_index < shard_count):
        raise ValueError("invalid corpus shard identity")
    fixture_labels = sorted({task.split(":", 2)[2] for task in inventory["tasks"]
                             if task.startswith(("corpus:reject:", "corpus:positive:", "corpus:trap:"))})
    owner = {label: ordinal % shard_count for ordinal, label in enumerate(fixture_labels)}
    tasks = []
    for task in inventory["tasks"]:
        if task == "corpus:native-c-import-sanitizers":
            if shard_index == 0:
                tasks.append(task)
        elif task == "corpus:direct-required-coverage":
            if shard_index == 0:
                tasks.append(task)
        elif owner[task.split(":", 2)[2]] == shard_index:
            tasks.append(task)
    operations = []
    for operation in inventory["operations"]:
        label = operation.split(":", 3)[2]
        if owner[label] == shard_index:
            operations.append(operation)
    return {"tasks": tasks, "operations": operations}


def default_output_dir(phase="all", shard_index=None, shard_count=None):
    """Return a phase/shard-private evidence directory.

    The complete serial gate keeps the historical outputs/conformance path.
    Partial phases and shards get their own subdirectory so they can run
    concurrently in one checkout without overwriting each other's receipts.
    """
    base = ROOT/"outputs"/"conformance"
    if phase == "all" and shard_index is None:
        return base
    return base/(phase if shard_index is None else f"{phase}-shard-{shard_index}-of-{shard_count}")


def verify_checked_docs(paths, evaluate, output, *, show=print):
    """Run the checked documentation gate on the command coordinator."""
    from crank_lang.tooling.doc_tests import checked_report
    from crank_lang.tooling.item_docs import diagnostic_text

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    receipt = output / "checked-docs.json"
    receipt.unlink(missing_ok=True)
    report = checked_report(paths, evaluate, compile_path, root=ROOT)
    receipt.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for diagnostic in report["diagnostics"]:
        show(diagnostic_text(diagnostic))
    for example in report["examples"]:
        if example["ok"]: continue
        identity = example["id"]
        show("FAIL {file}:{kind}:{name}:{occurrence}:{ordinal}: ".format(**identity) + example["reason"])
    show(f"{report['passed']}/{report['total']} checked doc examples passed; {receipt}")
    return report


def verify(phase="all", shard_index=None, shard_count=None, output_dir=None, *, checked_docs=(), doc_evaluate=None):
    if checked_docs and (shard_index is not None or shard_count is not None):
        raise ValueError("--checked-docs runs on the verify coordinator, without explicit shards")
    if phase == "docs" and not checked_docs:
        raise ValueError("--phase docs requires --checked-docs PATH")
    if (shard_index is None) != (shard_count is None):
        raise ValueError("shard index and count must be supplied together")
    if shard_index is not None:
        if phase not in {"units", "corpus"}:
            raise ValueError("sharding is supported only for units and corpus")
        if phase == "corpus":
            shard_plan = corpus_shard_inventory(ROOT, shard_index, shard_count)
        elif (type(shard_index) is not int or type(shard_count) is not int
              or shard_count < 1 or not 0 <= shard_index < shard_count):
            raise ValueError("invalid unit shard identity")
        else:
            shard_plan = None
    else:
        shard_plan = None
    start=time.monotonic(); results=[]
    if phase not in {"all", "units", "corpus", "docs"}:
        raise ValueError(f"unknown conformance phase: {phase}")
    direct_coverage = {"supported": [], "unsupported": [], "comparisons": 0}
    output=Path(output_dir) if output_dir is not None else default_output_dir(phase, shard_index, shard_count)
    output.mkdir(parents=True,exist_ok=True)
    docs_report = None
    if checked_docs:
        if doc_evaluate is None:
            raise ValueError("checked docs require the command's example evaluator")
        docs_report = verify_checked_docs(checked_docs, doc_evaluate, output)
    docs_ok = docs_report is None or docs_report["ok"]
    if phase == "docs":
        return 0 if docs_ok else 1

    planned_tasks=[]; attempted_tasks=[]; completed_tasks=[]
    planned_operations=[]; attempted_operations=[]; completed_operations=[]
    if shard_plan is not None and phase == "corpus":
        planned_operations.extend(shard_plan["operations"])
    unit_inventory_receipt=None
    selected_tasks = None if shard_plan is None else set(shard_plan["tasks"])
    selected_operations = None if shard_plan is None else set(shard_plan["operations"])
    def task(key):
        if selected_tasks is None or key in selected_tasks:
            planned_tasks.append(key)
    def begin(key):
        if selected_tasks is None or key in selected_tasks:
            attempted_tasks.append(key)
    def complete(key):
        if selected_tasks is None or key in selected_tasks:
            completed_tasks.append(key)
    def operation(key):
        if selected_operations is None or key in selected_operations:
            planned_operations.append(key)
    def begin_operation(key):
        if selected_operations is None or key in selected_operations:
            attempted_operations.append(key)
    def complete_operation(key):
        if selected_operations is None or key in selected_operations:
            completed_operations.append(key)
    def record(label,okay,detail=""):
        if isinstance(detail,bytes): detail=detail.decode(errors="replace")
        results.append({"case":label,"passed":bool(okay),"detail":detail})
        print(f"{'PASS' if okay else 'FAIL'} {label}"+(f": {detail}" if detail else ""),flush=True)
    def direct_artifact(ir, folder, label):
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        dest = folder / "direct-wasm"
        try:
            with verification("direct-wasm"):
                build_direct(ir, dest)
        except Fault as error:
            if error.diagnostic.code != "W001": raise
            if label in DIRECT_REQUIRED:
                raise ValueError(f"Known-supported direct-Wasm fixture regressed: {label}: {error.diagnostic.message}") from error
            direct_coverage["unsupported"].append({"case": label, "reason": error.diagnostic.message})
            return None
        direct_coverage["supported"].append(label)
        return dest
    def compare_direct(reference, direct, label, sample=b""):
        if direct is None: return
        run = command(["node", ROOT / "runtime/js/wasm-differential.mjs", reference, direct], sample)
        compared = json.loads(run.stdout)["compared"] if run.returncode == 0 else 0
        okay = run.returncode == 0 and compared > 0
        detail = run.stderr.decode() if run.returncode else "no executable entries" if not compared else ""
        record(label + " direct/Clang Wasm differential", okay, detail)
        if okay: direct_coverage["comparisons"] += compared
    # The full suite includes compiled multi-engine application checks. Allow
    # headroom for the growing suite and shared machines without skipping tests.
    if phase in {"all", "units"}:
        task("units:unittest-discovery")
        begin("units:unittest-discovery")
        receipt_path = output / "unit.receipt.json"
        receipt_path.unlink(missing_ok=True)
        print("Starting compiler unit tests (nested output is buffered until completion)", flush=True)
        try:
            unit_command = [sys.executable,ROOT/"scripts"/"ci_units.py","--tests",ROOT/"tests",
                            "--receipt",receipt_path]
            if shard_index is not None:
                unit_command.extend(["--shard-index", str(shard_index), "--shard-count", str(shard_count)])
            unit = command(unit_command, timeout=unit_test_timeout())
        except subprocess.TimeoutExpired as error:
            unit = error
        unit_stdout = getattr(unit, "stdout", None)
        if unit_stdout is None:
            unit_stdout = getattr(unit, "output", b"") or b""
        unit_stderr = getattr(unit, "stderr", b"") or b""
        (output / "unit.stdout.log").write_bytes(unit_stdout)
        (output / "unit.stderr.log").write_bytes(unit_stderr)
        unit_timed_out = isinstance(unit, subprocess.TimeoutExpired)
        try:
            inventory = json.loads(receipt_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            inventory = {"format":"missing", "complete":False, "passed":False,
                         "error":"unit receipt missing or malformed"}
        unit_inventory_receipt = inventory
        receipt_error = ""
        try:
            from scripts.ci_units import validate_receipt
            validate_receipt(inventory)
        except (ImportError, ValueError) as error:
            receipt_error = str(error)
        unit_okay = not unit_timed_out and unit.returncode == 0 and not receipt_error
        unit_detail = (f"unit tests timed out after {unit.timeout}s" if unit_timed_out
                       else receipt_error or unit_stderr.decode(errors="replace") if not unit_okay else "")
        record("compiler unit tests", unit_okay, unit_detail)
        if unit_okay:
            complete("units:unittest-discovery")
        if phase == "units":
            summary={"format":"unified.conformance.v2", "phase":phase,
                     "complete":sorted(planned_tasks)==sorted(completed_tasks),
                     "elapsed_seconds":round(time.monotonic()-start,2),
                     "passed":sum(r["passed"] for r in results),"total":len(results),
                     "results":results,"planned_tasks":planned_tasks,
                     "attempted_tasks":attempted_tasks,"completed_tasks":completed_tasks,
                     "unit_inventory":inventory,
                     "direct_wasm":direct_coverage}
            if shard_index is not None:
                summary.update(shard_index=shard_index, shard_count=shard_count)
            if docs_report is not None:
                summary["checked_docs"] = docs_report
            (output/"report.json").write_text(json.dumps(summary,indent=2)+"\n")
            print(output/"report.json")
            return 0 if docs_ok and summary["complete"] and all(r["passed"] for r in results) else 1
    if phase not in {"all", "corpus"}:
        raise ValueError(f"unknown conformance phase: {phase}")
    sanitizer_task="corpus:native-c-import-sanitizers"
    task(sanitizer_task); begin(sanitizer_task)
    if selected_tasks is None or sanitizer_task in selected_tasks:
        for result in verify_native_c_import_sanitizers(output / "native-c-interop"):
            record(result["case"], result["passed"], result["detail"])
    complete(sanitizer_task)
    reject_paths=[*sorted((ROOT/"examples"/"invalid").glob("*.crk")),*sorted((ROOT/"tests"/"reject").rglob("main.crk")),*sorted((ROOT/"tests"/"reject").glob("*.crk"))]
    paths=[*sorted((ROOT/"examples").glob("*.crk")),*sorted((ROOT/"tests"/"pass").glob("*.crk")),
           *sorted((ROOT/"tests"/"exit").glob("*.crk")),ROOT/"examples"/"cli"/"main.crk"]
    trap_paths=sorted((ROOT/"tests"/"trap").glob("*.crk"))
    if shard_plan is None:
        planning_error=None
        try:
            for path in [*paths, *trap_paths]:
                ir=_corpus_program(path)
                label=str(path.relative_to(ROOT))
                kind="trap" if path in trap_paths else "positive"
                operation(f"corpus:{kind}:{label}:direct:debug")
                operation(f"corpus:{kind}:{label}:direct:release")
                if kind == "positive":
                    operation(f"corpus:{kind}:{label}:main:debug")
                    operation(f"corpus:{kind}:{label}:main:release")
                    operation(f"corpus:{kind}:{label}:sanitizer")
                    for ordinal, test in enumerate(ir.tests):
                        name=test.attrs.get("test_name", str(test))
                        for mode in ("debug", "release"):
                            operation(f"corpus:{kind}:{label}:embedded:{ordinal}:{name}:{mode}")
                else:
                    operation(f"corpus:{kind}:{label}:runtime:debug")
                    operation(f"corpus:{kind}:{label}:runtime:release")
        except Exception as error:
            record("corpus operation inventory planning",False,str(error))
    for path in reject_paths:
        key="corpus:reject:"+str(path.relative_to(ROOT))
        if selected_tasks is not None and key not in selected_tasks:
            continue
        task(key); begin(key)
        expected=path.read_text().splitlines()[0].removeprefix("// expect: ").strip()
        try: checked(path); record("reject "+str(path.relative_to(ROOT)),False,"accepted invalid program")
        except Fault as e: record("reject "+str(path.relative_to(ROOT)),e.diagnostic.code==expected,e.diagnostic.code)
        except Exception as e: record("reject "+path.name,False,repr(e))
        complete(key)
    paths=[*sorted((ROOT/"examples").glob("*.crk")),*sorted((ROOT/"tests"/"pass").glob("*.crk")),
           *sorted((ROOT/"tests"/"exit").glob("*.crk")),ROOT/"examples"/"cli"/"main.crk"]
    for path in paths:
        label=str(path.relative_to(ROOT)); key="corpus:positive:"+label
        if selected_tasks is not None and key not in selected_tasks:
            continue
        task(key); begin(key); folder=output/path.parent.name/path.stem
        try:
            expected_exit, expected_output = 0, None
            if path.parent.name == "exit":
                lines = path.read_text().splitlines()
                expected_exit = int(lines[0].removeprefix("// exit: "))
                expected_output = json.loads(lines[1].removeprefix("// output: ")).encode()
            with verification("both"):
                ir=_corpus_program(path)
            direct = direct_artifact(ir, folder, label)
            # Interpreter reference for every embedded test.
            references={}
            for i,t in enumerate(ir.tests):
                lines=[]; vm=Interpreter(ir,lambda text:lines.append((text+"\n").encode()),input_reader=lambda n:b"",byte_writer=lines.append); vm.test(t)
                if vm.live: raise AssertionError(f"Interpreter leaked {vm.live} allocation(s)")
                references[f"__test_{i}"]=b"".join(lines)
            for release in (False,True):
                mode="release" if release else "debug"; dest=folder/mode
                with verification("both"):
                    artifacts,manifest=build(ir,dest,optimize=release)
                sample=(path.parent/"sample.txt").read_bytes() if (path.parent/"sample.txt").exists() else b""
                direct_key=f"corpus:positive:{label}:direct:{mode}"; begin_operation(direct_key)
                compare_direct(dest, direct, f"{label} {mode}", sample)
                complete_operation(direct_key)
                for name,reference in references.items():
                    ordinal=name.removeprefix("__test_")
                    test_key=f"corpus:positive:{label}:embedded:{ordinal}:{manifest[name]['test_name']}:{mode}"
                    begin_operation(test_key)
                    native=command([sys.executable,ROOT/"crank","call",dest,name])
                    wasm=command(["node",ROOT/"runtime/js/wasm-call.mjs",dest,name])
                    okay=native.returncode==wasm.returncode==0 and native.stdout==wasm.stdout==reference
                    record(f"{label} {mode} {manifest[name]['test_name']}",okay,"" if okay else repr({"reference":reference,"native":native.stdout.decode()+native.stderr.decode(),"wasm":wasm.stdout.decode()+wasm.stderr.decode()}))
                    complete_operation(test_key)
                main_key=f"corpus:positive:{label}:main:{mode}"; begin_operation(main_key)
                sample=(path.parent/"sample.txt").read_bytes() if (path.parent/"sample.txt").exists() else b""
                native=command([dest/"program"],sample)
                wasm=command(["node",ROOT/"runtime/js/wasm-call.mjs",dest,"__run"],sample)
                interpreted=command([sys.executable,ROOT/"crank","run",path],sample)
                okay=(native.returncode==wasm.returncode==interpreted.returncode==expected_exit
                      and native.stdout==wasm.stdout==interpreted.stdout
                      and (expected_output is None or native.stdout==expected_output))
                record(f"{label} {mode} main output",okay,"" if okay else repr({"native":native.stdout.decode(),"wasm":wasm.stdout.decode(),"interpreter":interpreted.stdout.decode(),"stderr":native.stderr.decode()+wasm.stderr.decode()+interpreted.stderr.decode()}))
                complete_operation(main_key)
            # One instrumented executable runs all compiled tests in the same process.
            sanitizer_key=f"corpus:positive:{label}:sanitizer"; begin_operation(sanitizer_key)
            dest=folder/"debug"
            driver=dest/"sanitizer.c"
            calls="\n".join(f"{spec['symbol']}();" for name,spec in manifest.items() if name.startswith("__test_"))
            driver.write_text('#define main uni_original_main\n#include "module.c"\n#undef main\nint main(void) {\n'+calls+'\nif(uni_live_allocations) return 71; return uni_run();\n}\n')
            sanitized=command(["clang","-std=c11","-g","-O1","-fsanitize=address,undefined","-fsanitize-address-use-after-scope","-fno-omit-frame-pointer",driver,"-lm","-o",dest/"sanitized"],timeout=60)
            if sanitized.returncode: record(label+" sanitizer build",False,sanitized.stderr.decode())
            else:
                sample=(path.parent/"sample.txt").read_bytes() if (path.parent/"sample.txt").exists() else b""
                run=command([dest/"sanitized"],sample,env={**os.environ,"ASAN_OPTIONS":"detect_leaks=1:detect_stack_use_after_return=1:halt_on_error=1","UBSAN_OPTIONS":"halt_on_error=1"})
                okay=(run.returncode==expected_exit and not run.stderr
                      and (expected_output is None or run.stdout==expected_output))
                record(label+" address/undefined/leak sanitizers",okay,run.stderr.decode())
            complete_operation(sanitizer_key)
        except subprocess.TimeoutExpired as e:
            record(label,False,f"timed out after {e.timeout}s: {' '.join(map(str,e.cmd))}")
        except Exception as e:
            detail=e.stderr.decode() if isinstance(e,subprocess.CalledProcessError) and isinstance(e.stderr,bytes) else getattr(e,"stderr",None) or repr(e)
            record(label,False,detail)
        complete(key)
    for path in sorted((ROOT/"tests"/"trap").glob("*.crk")):
        key="corpus:trap:"+str(path.relative_to(ROOT))
        if selected_tasks is not None and key not in selected_tasks:
            continue
        task(key); begin(key)
        try:
            folder=output/"traps"/path.stem
            with verification("both"):
                ir=_corpus_program(path)
            direct = direct_artifact(ir, folder, str(path.relative_to(ROOT)))
            expected=path.read_text().splitlines()[0].removeprefix("// expect: ").strip()
            try: Interpreter(ir,lambda _:None).run(); code="none"
            except Fault as e: code=e.diagnostic.code
            for release in (False, True):
                mode = "release" if release else "debug"
                dest = folder / mode
                with verification("both"):
                    build(ir,dest,optimize=release)
                direct_key=f"corpus:trap:{path.relative_to(ROOT)}:direct:{mode}"; begin_operation(direct_key)
                compare_direct(dest, direct, f"runtime trap {path.name} {mode}")
                complete_operation(direct_key)
                native=command([dest/"program"]); wasm=command(["node",ROOT/"runtime/js/wasm-call.mjs",dest,"__run"])
                runtime_key=f"corpus:trap:{path.relative_to(ROOT)}:runtime:{mode}"; begin_operation(runtime_key)
                record(f"runtime trap {path.name} {mode}",code==expected and native.returncode!=0 and wasm.returncode!=0,f"interpreter={code}, native={native.returncode}, wasm={wasm.returncode}")
                complete_operation(runtime_key)
        except Exception as e: record("runtime trap "+path.name,False,str(e))
        complete(key)
    if shard_index is None or shard_count == 1:
        task("corpus:direct-required-coverage"); begin("corpus:direct-required-coverage")
        missing = DIRECT_REQUIRED - set(direct_coverage["supported"])
        record("direct Wasm required corpus coverage", not missing, ", ".join(sorted(missing)))
        complete("corpus:direct-required-coverage")
    elif shard_index == 0:
        task("corpus:direct-required-coverage"); begin("corpus:direct-required-coverage")
        record("direct Wasm required corpus coverage", True, "validated across shard receipts by aggregator")
        complete("corpus:direct-required-coverage")
    summary={"format":"unified.conformance.v2", "phase":phase,
             "complete":(sorted(planned_tasks)==sorted(completed_tasks)
                         and sorted(planned_operations)==sorted(completed_operations)),
             "elapsed_seconds":round(time.monotonic()-start,2),"passed":sum(r["passed"] for r in results),"total":len(results),"results":results,
             "planned_tasks":planned_tasks,"attempted_tasks":attempted_tasks,"completed_tasks":completed_tasks,
             "planned_operations":planned_operations,"attempted_operations":attempted_operations,
             "completed_operations":completed_operations,
             "unit_inventory":unit_inventory_receipt,"direct_wasm":direct_coverage}
    if shard_index is not None:
        summary.update(shard_index=shard_index, shard_count=shard_count)
    if docs_report is not None:
        summary["checked_docs"] = docs_report
    (output/"report.json").write_text(json.dumps(summary,indent=2)+"\n")
    print(f"\n{summary['passed']}/{summary['total']} conformance cases passed ({summary['elapsed_seconds']}s).")
    print(output/"report.json")
    return 0 if docs_ok and summary["complete"] and all(r["passed"] for r in results) else 1
