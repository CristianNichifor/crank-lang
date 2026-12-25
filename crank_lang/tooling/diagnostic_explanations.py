"""Offline diagnostic help from the compiler's code registry and checked language rules."""
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = 'docs/design/design-order.md'
CODE = re.compile(r'[EWRP][0-9]{3}')


def registry(text):
    """Read concrete entries only. Range reservations and historical numbers are not definitions."""
    section = text.split('## 3. Diagnostic code registry', 1)[1].split('\n## ', 1)[0]
    entries = {}
    for line in section.splitlines():
        if not line.startswith('|') or line.count('|') != 3:
            continue
        name, _, content = line.strip('| ').partition('|')
        name, content = name.strip(), content.strip()
        if 'superseded' in name:
            continue
        if CODE.fullmatch(name):
            entries[name] = content
        else:
            for item in content.split('; '):
                code, _, meaning = item.strip().partition(' ')
                if CODE.fullmatch(code) and not meaning.startswith(('retired', '(reserved', 'reserved')):
                    entries[code] = meaning.strip()
    return entries


# Some codes have only an assigned range in the registry. Others have multiple
# meanings. Keep these summaries in step with the checks that issue them.
MEANINGS = {
    'E160': 'An operation would copy an owner or use it after a move.',
    'E214': 'Raw pointer in an unsupported context, or an incompatible WASI target or profile.',
    'E215': 'Invalid C callback or a Wasm import without a WASI adapter.',
    'E216': 'Foreign ownership contract violation or missing WASI main function.',
    'E228': 'Unsupported trait method, borrowed trait view or method call form.',
    'E229': 'Missing closure capture or unsatisfied supertrait requirement.',
    'E230': 'Invalid trait hierarchy or a captured value whose lifetime is too short.',
    'E231': 'Invalid escaping closure construction or missing type for an associated function.',
    'E304': 'A spawn argument cannot be passed to a task in this mode or fails task.Givable.',
    'E320': 'Invalid extern "wasm" import or foreign bitcode on a non-native target.',
    'E330': 'Invalid Cleanup implementation.',
    'E332': 'A cleanup value is moved partially or on only some paths.',
    'E333': 'Source code called Cleanup.cleanup directly.',
    'E350': 'Invalid field alignment.',
    'E360': 'The call needs explicit compile-time arguments or closure parameter types.',
    'E361': 'Arguments disagree on the inferred compile-time value.',
    'E370': 'Unsupported pointer target type.',
    'E371': 'A slice borrowed from an unsafe block escapes the block.',
    'E374': 'A core module contains an unsafe block or foreign declaration.',
    'E375': 'The operation requires a lexical unsafe block.',
    'E377': 'Invalid conversion involving a pointer or function.',
    'E380': 'Invalid argument types for an integer operation.',
    'E382': 'A checked arithmetic operation is known to trap.',
    'E384': 'A number operation needs its qualified name.',
    'E385': 'Invalid vector element type or lane count.',
    'E386': 'Invalid compile-time lane index.',
    'E387': 'The operation does not support this vector element type.',
    'E388': 'The vector operands differ in shape.',
    'E389': 'A SIMD vector cannot cross the C ABI.',
    'E390': 'Iteration through Iterable requires a named place.',
    'E391': 'The for mut loop needs a usable MutableIterable implementation.',
    'E700': 'The wildcard arm must occur once, last.',
    'E701': 'Incompatible match arms.',
    'E702': 'Non-exhaustive match.',
    'E703': 'Unsupported pattern form.',
    'E704': 'This value cannot be matched, or not with match borrow.',
    'E705': 'Unsupported constant expression or initializer.',
    'E706': 'Constant evaluation would trap or exceed the type range.',
    'E707': 'Cyclic constant definitions.',
    'E708': 'The constant would hold a value with ownership restrictions.',
    'E709': 'Recursive type alias or duplicate alias name.',
    'E710': 'The function cannot be used as a plain function value.',
    'E711': 'Unsupported function value signature.',
    'E712': 'Every path through the function calls itself.',
    'E713': 'A stored view escapes its backing storage or appears in an unsupported container.',
    'E714': 'A view field needs a borrow from compatible named storage.',
    'E715': 'A live view or mutable result still borrows this storage.',
    'E720': 'A --no-trap build could not prove an operation safe.',
    'E721': 'A freestanding native build reaches a hosted dependency or native allocator provider.',
    'E740': 'A base module reaches a hosted intrinsic.',
    'E752': 'Unknown or missing field in a pattern.',
    'E753': 'A field is bound twice in one pattern.',
    'E754': 'A field pattern takes apart a borrowed value.',
    'E817': 'The repeated build produced different artifacts under --reproduce-check.',
    'R011': 'Stack overflow.',
    'W300': 'Every task of a parallel scope starts a program, so all run on the caller.',
    'W330': 'A binding with a Cleanup implementation is unused.',
    'W378': 'The raw offset or access may leave the allocation.',
    'E378': 'Strict unsafe checking rejected a raw offset or access extent.',
    'W379': 'A raw slice argument may overlap a writable loan.',
    'E379': 'Strict unsafe checking rejects possibly overlapping raw slice arguments.',
    'W370': 'An unsafe block contains no operation that requires it.',
}

VIEWS = 'stored-views.md'
TRAITS = 'borrowed-dispatch.md'
ABI = 'c-interop.md'
WORKERS = 'wasm-workers.md'
LOOPS = 'iteration.md'
C_INPUTS = 'collections.md'
PROFILE = 'resource-profiles.md'
BASICS = 'agent-quick-reference.md'

# A remedy is scoped to the situation it describes. A single code can be issued
# by several checks, so callers should still read the diagnostic at the site.
GUIDANCE = {
    **{code: ('c-interop.md', 'Use a checked slice or an offset within a known fixed array. A one-past pointer must never be dereferenced.')
       for code in ('W378', 'E378')},
    **{code: ('c-interop.md', 'Use disjoint checked subslices of one view, or lend storage to one operation at a time.')
       for code in ('W379', 'E379')},
    'E002': (BASICS, 'Read the expected token at the first error. Use braces for blocks and write a loop as for i in 0..n { ... }.'),
    'E103': (LOOPS, 'Compare the expected and actual types. For a range loop, give both endpoints the same integer type. Two untyped integer literals count in usize.'),
    'E106': (LOOPS, 'Place break or continue inside the body of the loop it controls.'),
    'E109': (LOOPS, 'Check the label spelling and verify that the named loop encloses this statement.'),
    'E110': (BASICS, 'Use a mut binding for writable storage and a mut parameter for an exclusive loan. A read-only view cannot grant write access.'),
    'E112': (VIEWS, 'Separate overlapping accesses. For two mutable subslices, use one immutable boundary for both halves, such as a[0..n] and a[n..]. Avoid passing the whole collection beside a part.'),
    'E151': (BASICS, 'Handle a fallible call with catch or propagate it with try in a function whose error type includes the failure.'),
    'E160': (BASICS, 'Transfer ownership once with move and stop using the old binding. If the caller needs the value afterward, borrow it with ref or mut instead.'),
    'E171': (VIEWS, 'Bind the backing array or slice before creating the view and keep it alive through the last use.'),
    'E172': (VIEWS, 'Find the last use of the loan. After a split, lend disjoint parts separately and wait for each task to join before using its part or the whole again. For a shared task argument, inspect the field named in the diagnostic.'),
    'E192': (BASICS, 'Cover every possible variant or add a final wildcard arm for the remaining cases.'),
    'E203': (BASICS, 'Import a bundled module as a whole, for example import "core:text", and qualify its members.'),
    'E208': (PROFILE, 'Check which host modules the target platform provides. Put platform-specific calls in a module with target-specific implementations.'),
    'E209': (PROFILE, 'Build core:process for native. For core:net use hosted native or hosted Wasm with a launcher grant, or --wasi with --wasi-socket for a preconnected stream or --wasi-requests for one dial or accept, or --wasi-batch for ordered requests. Address parsing alone can use core:net_address.'),
    'E210': (ABI, 'Check the declared ABI, parameter modes, result type and symbol name against the foreign declaration.'),
    'E212': (ABI, 'Build with --target native or isolate C declarations and native allocator providers in the native implementation.'),
    'E214': (ABI, 'Check the pointer signature and lexical unsafe boundary. For --wasi use --target wasm with the hosted profile.'),
    'E215': (ABI, 'Inspect the callback signature and body. For WASI imports, use only operations the WASI adapter provides.'),
    'E216': (ABI, 'Check which side owns each value crossing the foreign call. A WASI command also needs main.'),
    'E223': (TRAITS, 'Check that an implementation for the concrete type is in scope. For generic code declare the required trait bound.'),
    'E228': (TRAITS, 'Use Trait.method(...) for a qualified call. For indirect dispatch, use a non-generic function with an object-safe trait. Match a mut Self receiver with mut dyn. Pass scalars or plain records with public scalar leaves and keep the result payload scalar or void.'),
    'E229': (BASICS, 'List each local used by a closure in its captures. Check the trait bounds if the message concerns a derived implementation.'),
    'E238': (WORKERS, 'Remove the manual impl. The compiler derives task.Givable and task.Shareable from the fields.'),
    'E301': (WORKERS, 'Spawn a direct call to a named function. For Wasm workers use at least two adjacent eligible compute spawns and inspect crank effects FILE --target wasm.'),
    'E303': (WORKERS, 'Keep the handle and its scope inside task_scope. Join the task there and pass the result out.'),
    'E304': (WORKERS, 'Inspect the field named in the diagnostic. Keep C pointers and CFn values out of the spawned arguments. Check worker eligibility with crank effects FILE --target wasm.'),
    'E305': (WORKERS, 'Move the foreign call out of the spawned function. Wasm workers require compute-only tasks.'),
    'E309': (WORKERS, 'Bind a spawn with let at the top level of the innermost task_scope. For workers use task.parallel(host) and inspect crank effects FILE --target wasm.'),
    'E311': (BASICS, 'Include the propagated error enum in the enclosing error type or use catch to handle the failure locally.'),
    'E320': (ABI, 'Check the Wasm import declaration and remove duplicate names. Supply foreign bitcode only for native builds.'),
    'E325': (ABI, 'Check exported symbol names and use parameter and result types expressible in the generated C header.'),
    'E331': (BASICS, 'Consume the value on each required exit. For a file, register defer fs.discard(move file) after opening it, or arrange an explicit close on each path.'),
    'E332': (BASICS, 'Move the entire cleanup value on all continuing paths or keep it live on all of them. Borrow a payload when matching.'),
    'E389': (ABI, 'Keep vectors inside the implementation and expose scalar data across the C ABI.'),
    'E390': (LOOPS, 'Bind the collection to a local first, then write for item in items { ... } so the loop can read the same place at every step.'),
    'E391': (LOOPS, 'Bring MutableIterable and the implementation for the collection into scope. For a generic loop, walk a mut parameter and supply a concrete type at the call.'),
    'E410': (PROFILE, 'Follow the reported call chain to the responsible library. Remove the dependency or declare only the permission it needs in crank.toml. A permission alone supplies no host grant.'),
    'E710': (TRAITS, 'Use a plain non-generic function without borrowed, comptime or capability parameters as a function value. For a receiver, consider a borrowed trait view.'),
    'E711': (TRAITS, 'Check each parameter and the result. For records, use copyable data with public scalar fields. Use a direct call for borrowed arguments.'),
    'E713': (VIEWS, 'Avoid returning a view into a local. Borrow from a suitable caller parameter or return owned storage.'),
    'E714': (VIEWS, 'Name the backing storage. Borrow an array through a slice such as a[0..] and use writable storage for a mutable field.'),
    'E715': (VIEWS, 'Finish using the mutable result or view before accessing the same backing storage through a different path.'),
    'E720': (PROFILE, 'Identify the operation that may trap. For indexing, inspect the missing proof with crank --explain-checks FILE and check that the loop bound belongs to the indexed collection.'),
    'E721': (PROFILE, 'Remove hosted dependencies from the reachable call graph or build for a hosted environment.'),
    'E810': (PROFILE, 'Supply a positive --memory-limit such as 16MiB for --profile bounded and omit --wasm-memory-pages.'),
    'E820': ('checked-docs.md', 'Place the /// block directly above a top-level declaration without a blank line. Use // for local notes.'),
    'E821': ('checked-docs.md', 'Check the spelling and visibility of the linked name or member. Use a code span for literal brackets.'),
    'E822': ('checked-docs.md', 'Use a named scalar or string constant inside braces. Put literal examples or runtime expressions in a code span.'),
    'E823': (C_INPUTS, 'Compare the file with the rules. Only its author should change c-inputs.toml or the objects it names.'),
    'E824': (C_INPUTS, 'Install the development package of the system library in a version that the library was written for.'),
    'P001': (PROFILE, 'Follow calls from the entry point to the hosted operation. Remove it from reachable freestanding code or choose a hosted build.'),
    'R004': (LOOPS, 'Check that each index is below the collection length and each slice has ordered endpoints within the same collection.'),
}


def references():
    """Every page a lookup reads or names. A local installation ships exactly these."""
    return sorted({REGISTRY, *(f'docs/reference/{guide}' for guide, _ in GUIDANCE.values())})


def location(reference):
    """Spell a reference so it opens from the current directory, wherever the toolchain lives."""
    try:
        local = Path.cwd().resolve() == ROOT
    except OSError:
        local = False
    return reference if local else str(ROOT / reference)


def lookup(code):
    code = code.strip().upper()
    result = {'schema': 'crank.diagnostic_explanation', 'version': 1, 'code': code, 'ok': False}
    if not CODE.fullmatch(code):
        return {**result, 'error': 'Expected a diagnostic code such as E160, W001, R004 or P001.'}
    summary = MEANINGS.get(code)
    if code.startswith('R03'):
        from crank_lang.interpreter.runtime import RAW_ACCESS_TRAPS
        summary = RAW_ACCESS_TRAPS.get(code)
    if not summary:
        try:
            summary = registry((ROOT / REGISTRY).read_text(encoding='utf-8')).get(code)
        except (OSError, IndexError):
            return {**result, 'error': f'Cannot read the diagnostic registry at {ROOT / REGISTRY}. '
                                       'Use a complete checkout or a toolchain from scripts/install.py.'}
    if not summary:
        return {**result, 'error': f'No explanation for {code}. Check the code in the original diagnostic.'}
    guide, suggestion = GUIDANCE.get(code, (None, None))
    return {**result, 'ok': True, 'summary': summary, 'suggestion': suggestion,
            'reference': f'docs/reference/{guide}' if guide else REGISTRY}


def explain(code, *, as_json=False):
    result = lookup(code)
    if as_json:
        print(json.dumps(result, indent=2))
    elif not result['ok']:
        print(result['error'], file=sys.stderr)
    else:
        print(result['code'], result['summary'])
        if result['suggestion']:
            print('\n' + result['suggestion'])
        print('\nSee ' + location(result['reference']))
    return 0 if result['ok'] else 1
