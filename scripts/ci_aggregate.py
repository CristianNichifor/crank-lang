#!/usr/bin/env python3
"""Fail-closed validation of the three correctness phase receipts."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PHASES=('units','corpus','wasmtime')
SHARD_COUNTS={'units':48,'corpus':24}
REQUIRED=('format','commit','source_hash','arch','machine','run_id','attempt',
          'phase','command','timeout_seconds','status','completed','sources')

ROOT=Path(__file__).resolve().parents[1]


def checkout_sources():
    names=subprocess.check_output(
        ['git','ls-files','-z','--cached','--others','--exclude-standard'],
        cwd=ROOT).decode().split('\0')
    result={}
    for name in names:
        path=ROOT/name
        if path.is_file(): result[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def inventory_hash(sources):
    raw=''.join(f'{name}\0{sources[name]}\n' for name in sorted(sources)).encode()
    return hashlib.sha256(raw).hexdigest()


def expected_wasmtime_schedule():
    """Derive variant/call counts from the runner's fixture configuration."""
    spec=importlib.util.spec_from_file_location('ci_wasmtime_config', ROOT/'scripts/check_wasmtime.py')
    if spec is None or spec.loader is None:
        raise ValueError('wasmtime: cannot load schedule configuration')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result={}
    digest=lambda data: hashlib.sha256(data).hexdigest()
    def calls(schedule, repeats=3):
        return [{'export':name,'args':[], 'input_bytes':len(data),
                 'input_sha256':digest(data),'round':repeat}
                for repeat in range(repeats) for name,data in schedule]
    backends=('direct','clang')
    for source, expected in module.GROWABLE:
        schedule=([('__run', (ROOT/'examples'/'config'/name).read_bytes())
                   for name, _status, _out in module.CONFIG_FILES]
                  if isinstance(expected,list) else [('__run',b'')])
        for backend in backends: result[('growable',backend,source)]=calls(schedule)
    for source, _pages, probes in module.BOUNDED:
        schedule=[(name,b'') for name, _status, _out in probes]
        for backend in backends: result[('bounded',backend,source)]=calls(schedule)
    small=(ROOT/'examples'/'config'/module.CONFIG_FILES[0][0]).read_bytes()
    bad=(ROOT/'examples'/'config'/module.CONFIG_FILES[1][0]).read_bytes()
    big=module.big_config()
    oom_schedule=[('__run',small),('__run',big),('__run',small),('__run',bad),('__run',small)]
    for backend in backends: result[('bounded-oom',backend,module.BOUNDED_OOM[0])]=calls(oom_schedule)
    for source, _expected, _probe in module.FOUNDATIONS:
        for backend in backends: result[('foundation',backend,source)]=calls([('__run',b''),('probe',b'')])
    for backend in backends:
        result[('fixed-region',backend,'fixed-region-nested.crk')]=calls([('probe',b''),('live',b'')])
    for source, _expected in module.READONLY:
        for backend in backends: result[('readonly',backend,source)]=calls([('__run',b'')])
    read=module.READONLY_INPUT; big=module.big_config()
    schedule=[('__run',b''),('__run',read),('__run',big),('__run',read),('live',b'')]
    for backend in backends:
        result[('readonly',backend,'readonly-input.crk')]=calls(schedule)
    for backend in backends:
        result[('trap',backend,'trap.crk')]=[
            {'export':'ok','args':[],'input_bytes':0,'input_sha256':digest(b''),'round':0},
            {'export':'at','args':[2],'input_bytes':0,'input_sha256':digest(b''),'round':0},
            {'export':'at','args':[3],'input_bytes':0,'input_sha256':digest(b''),'round':0}]
        result[('component',backend,'component.crk')]=[
            {'export':name,'args':[],'input_bytes':0,'input_sha256':digest(b''),'round':number}
            for number, (name, *_) in enumerate(module.COMPONENT_CASES)]
        result[('wasi-files',backend,module.WASI_FILES)]=[
            {'export':'_start','args':[case],'input_bytes':0,'input_sha256':digest(b''),'round':0}
            for case, _expected in module.WASI_CASES]
        for source in module.SHOWCASES:
            result[('showcase',backend,source)]=[
                {'export':'_start','args':words,'input_bytes':0,'input_sha256':digest(b''),'round':number}
                for number, (words, *_) in enumerate(module.showcase_rounds(ROOT, source))]
    return result


def check_inventory(phase, receipt):
    inventory=receipt.get('inventory')
    if isinstance(inventory,dict):
        expected=inventory.get('expected')
        attempted=inventory.get('attempted')
        completed=inventory.get('completed')
    else:
        # Keep the envelope flat for phase implementations that write the
        # receipt directly, while accepting the structured form for callers
        # that nest their inventory.
        expected=receipt.get('planned_tasks')
        attempted=receipt.get('attempted_tasks')
        completed=receipt.get('completed_tasks')
    if not all(isinstance(value,list) for value in (expected,attempted,completed)):
        raise ValueError(f'{phase}: inventory lists (planned_tasks/attempted_tasks/completed_tasks) are required')
    # Canonical JSON preserves occurrence identity and rejects duplicate task
    # receipts without assuming task IDs are globally unique strings.
    key=lambda value: json.dumps(value,sort_keys=True,separators=(',',':'))
    if len({key(value) for value in expected}) != len(expected):
        raise ValueError(f'{phase}: duplicate expected tasks')
    if len({key(value) for value in attempted}) != len(attempted):
        raise ValueError(f'{phase}: duplicate attempted tasks')
    if len({key(value) for value in completed}) != len(completed):
        raise ValueError(f'{phase}: duplicate completed tasks')
    if {key(value) for value in expected} != {key(value) for value in completed}:
        raise ValueError(f'{phase}: expected task union is incomplete or overlapping')
    if {key(value) for value in attempted} != {key(value) for value in expected}:
        raise ValueError(f'{phase}: attempted task union is incomplete')
    if phase == 'units':
        unit=receipt.get('unit_inventory')
        if not isinstance(unit,dict):
            raise ValueError('units: missing unit inventory')
        try:
            from scripts.ci_units import validate_receipt
            validate_receipt(unit)
        except (ImportError, ValueError) as error:
            raise ValueError(f'units: {error}') from error
    if phase == 'corpus':
        for field in ('planned_operations','attempted_operations','completed_operations'):
            if not isinstance(receipt.get(field),list) or not receipt[field]:
                raise ValueError(f'corpus: missing {field} inventory')
        canonical=lambda value: json.dumps(value,sort_keys=True,separators=(',',':'))
        planned={canonical(value) for value in receipt['planned_operations']}
        completed={canonical(value) for value in receipt['completed_operations']}
        attempted={canonical(value) for value in receipt['attempted_operations']}
        if len(planned) != len(receipt['planned_operations']) or len(completed) != len(receipt['completed_operations']) or len(attempted) != len(receipt['attempted_operations']):
            raise ValueError('corpus: duplicate operation inventory')
        if 'shard_index' not in receipt:
            try:
                from tools.checks.conformance import corpus_inventory
                checkout_plan = corpus_inventory(ROOT)
                independent={canonical(value) for value in checkout_plan['operations']}
                if {canonical(value) for value in expected} != {canonical(value) for value in checkout_plan['tasks']}:
                    raise ValueError('fixture tasks differ from independent plan')
            except Exception as error:
                raise ValueError(f'corpus: independent inventory planning failed: {error}') from error
            if planned != independent:
                raise ValueError('corpus: operation inventory differs from independent plan')
        elif (type(receipt.get('shard_index')) is not int or type(receipt.get('shard_count')) is not int
              or receipt['shard_count'] < 1 or not 0 <= receipt['shard_index'] < receipt['shard_count']):
            raise ValueError('corpus: invalid shard identity')
        if completed != planned or attempted != planned:
            raise ValueError('corpus: operation inventory is incomplete')
    if phase == 'wasmtime' and receipt.get('post_hashes_verified') is True:
        schedule=inventory if isinstance(inventory,dict) else receipt
        expected_schedule=expected_wasmtime_schedule()
        observed={}
        for task in expected:
            if not isinstance(task,dict):
                raise ValueError('wasmtime: malformed variant identity')
            key=(task.get('group'),task.get('backend'),task.get('source'))
            calls_for_variant=task.get('calls')
            if key in observed: raise ValueError('wasmtime: duplicate variant identity')
            observed[key]=calls_for_variant if isinstance(calls_for_variant,list) else None
        if set(observed) != set(expected_schedule):
            raise ValueError('wasmtime: variant set differs from runner configuration')
        canonical=lambda value: json.dumps(value,sort_keys=True,separators=(',',':'))
        for key, expected_calls in expected_schedule.items():
            actual_calls=observed[key]
            if actual_calls is None or len(actual_calls) != len(expected_calls):
                raise ValueError('wasmtime: call schedule differs from runner configuration')
            for actual, expected_call in zip(actual_calls, expected_calls):
                identity={field:actual.get(field) for field in ('export','args','input_bytes','input_sha256','round')} if isinstance(actual,dict) else None
                if identity is None or canonical(identity) != canonical(expected_call):
                    raise ValueError('wasmtime: ordered call identity differs from runner configuration')
        if set(schedule.get('expected_groups',[])) != {key[0] for key in expected_schedule}:
            raise ValueError('wasmtime: selected group inventory is incomplete')
        expected_total=sum(len(value) for value in expected_schedule.values())
        if schedule.get('expected_calls') != expected_total or schedule.get('completed_calls') != sum(len(value or []) for value in observed.values()):
            raise ValueError('wasmtime: exact configured call schedule was not completed')
        for task in expected:
            call_records=task.get('calls') if isinstance(task,dict) else None
            if not isinstance(call_records,list) or not call_records:
                raise ValueError('wasmtime: variant is missing call identities')
            for call in call_records:
                if not isinstance(call,dict) or not isinstance(call.get('export'),str):
                    raise ValueError('wasmtime: malformed export call identity')
                if not isinstance(call.get('input_bytes'),int) or not isinstance(call.get('input_sha256'),str):
                    raise ValueError('wasmtime: incomplete input call identity')


def load_receipts(root, phase, expected):
    pattern=f'{phase}.json' if expected == 1 else f'{phase}-shard-*.json'
    paths=sorted(root.rglob(pattern))
    all_phase_paths=sorted(root.rglob(f'{phase}*.json'))
    if set(paths) != set(all_phase_paths):
        raise ValueError(f'{phase}: legacy or unexpected receipts are mixed with this shard set')
    if len(paths) != expected:
        raise ValueError(f'{phase}: expected {expected} receipts, found {len(paths)}')
    values=[]
    for path in paths:
        try:
            value=json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f'{phase}: malformed receipt: {error}') from error
        if not isinstance(value,dict):
            raise ValueError(f'{phase}: receipt must be an object')
        missing=[key for key in REQUIRED if key not in value]
        if missing: raise ValueError(f'{phase}: missing fields: {", ".join(missing)}')
        values.append(value)
    if expected > 1:
        identities=[(item.get('shard_index'),item.get('shard_count')) for item in values]
        expected_ids={(i,expected) for i in range(expected)}
        if set(identities) != expected_ids or len(identities) != len(expected_ids):
            raise ValueError(f'{phase}: shard receipts are missing, duplicated, or mismatched')
        values.sort(key=lambda item:item['shard_index'])
    return values


def unit_expected_inventory():
    import unittest
    from scripts.ci_units import flatten
    loader=unittest.TestLoader()
    suite=loader.discover(str(ROOT/'tests'),pattern='test_*.py')
    tests=list(flatten(suite))
    if loader.errors:
        raise ValueError('units: independent discovery reported loader errors')
    return [test.id() for test in tests]


def validate_shard_unions(phase, receipts):
    canonical=lambda value: json.dumps(value,sort_keys=True,separators=(',',':'))
    if phase == 'units':
        full=unit_expected_inventory()
        if any(receipt['unit_inventory'].get('expected') != full for receipt in receipts):
            raise ValueError('units: shard discovery differs from independent full inventory')
        actual=[]
        for receipt in receipts:
            actual.extend(receipt['unit_inventory']['expected_occurrences'])
        wanted=[{'raw_id':raw,'occurrence_id':i} for i,raw in enumerate(full)]
        if sorted(map(canonical,actual)) != sorted(map(canonical,wanted)):
            raise ValueError('units: shard occurrence union is incomplete or overlapping')
    elif phase == 'corpus':
        from tools.checks.conformance import corpus_inventory, _partition_corpus_inventory, DIRECT_REQUIRED
        full=corpus_inventory(ROOT,jobs=os.cpu_count() or 1)
        task_union=[]; operation_union=[]; supported=set()
        for receipt in receipts:
            shard=_partition_corpus_inventory(full,receipt['shard_index'],receipt['shard_count'])
            if (receipt['planned_tasks'] != shard['tasks']
                    or receipt['planned_operations'] != shard['operations']):
                raise ValueError('corpus: shard inventory differs from deterministic partition')
            task_union.extend(receipt['planned_tasks'])
            operation_union.extend(receipt['planned_operations'])
            supported.update(receipt.get('direct_wasm',{}).get('supported',[]))
        if sorted(map(canonical,task_union)) != sorted(map(canonical,full['tasks'])):
            raise ValueError('corpus: shard task union is incomplete or overlapping')
        if sorted(map(canonical,operation_union)) != sorted(map(canonical,full['operations'])):
            raise ValueError('corpus: shard operation union is incomplete or overlapping')
        if not DIRECT_REQUIRED <= supported:
            raise ValueError('corpus: required direct-Wasm coverage is missing across shards')


def validate(root, *, arch, machine, commit, run_id, attempt, unit_shards=1, corpus_shards=1, reused=()):
    if type(unit_shards) is not int or unit_shards < 1 or type(corpus_shards) is not int or corpus_shards < 1:
        raise ValueError('shard counts must be positive integers')
    # A phase whose inputs already passed in an earlier run (scripts/ci_reuse_tested_inputs.py)
    # ran nothing here and leaves no receipts; at least one phase must have run.
    if not set(reused) <= set(PHASES):
        raise ValueError(f'unknown reused phases: {sorted(set(reused) - set(PHASES))}')
    ran=tuple(phase for phase in PHASES if phase not in reused)
    if not ran:
        raise ValueError('every phase was reused: nothing to aggregate')
    counts={'units':unit_shards,'corpus':corpus_shards}
    groups={phase:load_receipts(root,phase,counts.get(phase,1)) for phase in ran}
    receipts=[receipt for phase in ran for receipt in groups[phase]]
    errors=[]
    for expected in ran:
      for receipt in groups[expected]:
        label=f'{expected}: '
        if receipt['phase'] != expected: errors.append(label+'wrong phase')
        if receipt['format'] != 'unified.ci-receipt.v1': errors.append(label+'unknown format')
        if receipt['status'] != 'passed' or receipt['completed'] is not True:
            errors.append(label+'not completed successfully')
        if not isinstance(receipt.get('returncode'),int) or receipt['returncode'] != 0:
            errors.append(label+'missing or nonzero return code')
        if receipt.get('post_hashes_verified') is not True:
            errors.append(label+'source post-hash verification missing or failed')
        if expected in SHARD_COUNTS and counts[expected] > 1:
            if receipt.get('shard_count') != counts[expected]:
                errors.append(label+'shard count mismatch')
            if expected == 'units':
                unit=receipt.get('unit_inventory')
                if (not isinstance(unit,dict) or unit.get('shard_index') != receipt.get('shard_index')
                        or unit.get('shard_count') != receipt.get('shard_count')):
                    errors.append(label+'envelope and unit shard identities differ')
        if expected in {'units','corpus'} and (
                receipt.get('producer_format') != 'unified.conformance.v2' or
                receipt.get('producer_phase') != expected or
                receipt.get('producer_complete') is not True):
            errors.append(label+'missing or mismatched producer receipt')
        try:
            check_inventory(expected,receipt)
        except ValueError as error:
            errors.append(str(error))
        for key, wanted in (('arch',arch),('machine',machine),('commit',commit),
                            ('run_id',run_id),('attempt',attempt)):
            if str(receipt[key]) != str(wanted): errors.append(label+f'{key} mismatch')
        if not isinstance(receipt['sources'],dict) or not receipt['source_hash']:
            errors.append(label+'invalid source inventory')
        else:
            if inventory_hash(receipt['sources']) != receipt['source_hash']:
                errors.append(label+'source hash does not match receipt inventory')
    for phase in SHARD_COUNTS:
        if counts[phase] == 1 or phase not in ran:
            continue
        try:
            validate_shard_unions(phase,groups[phase])
        except (ValueError, KeyError) as error:
            errors.append(str(error))
    if len({(r['commit'],r['source_hash'],str(r['arch']),str(r['machine']),
             str(r['run_id']),str(r['attempt'])) for r in receipts}) != 1:
        errors.append('receipts do not share one source/run context')
    try:
        actual=checkout_sources()
        if any(r['sources'] != actual for r in receipts):
            errors.append('receipt source inventory differs from checked-out source')
        if any(r['source_hash'] != inventory_hash(actual) for r in receipts):
            errors.append('receipt source hash differs from checked-out source')
    except (OSError, subprocess.CalledProcessError) as error:
        errors.append(f'cannot derive checked-out source inventory: {error}')
    if errors: raise ValueError('; '.join(errors))
    if 'units' in ran:
        from scripts.ci_units import stale_times
        if message := stale_times([receipt['unit_inventory'] for receipt in groups['units']]):
            print(f'::notice title=Unit test times are stale::{message}')
    return {'format':'unified.ci-aggregate.v1','arch':arch,'machine':machine,
            'commit':commit,'source_hash':receipts[0]['source_hash'],
            'run_id':run_id,'attempt':attempt,
            'phases':list(ran),'reused':[phase for phase in PHASES if phase in reused],
            'status':'passed','completed':True}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact-dir',type=Path,required=True)
    parser.add_argument('--arch',required=True)
    parser.add_argument('--machine',required=True)
    parser.add_argument('--commit',required=True)
    parser.add_argument('--run-id',required=True)
    parser.add_argument('--attempt',required=True)
    parser.add_argument('--unit-shards',type=int,default=1)
    parser.add_argument('--corpus-shards',type=int,default=1)
    parser.add_argument('--reused',nargs='*',default=[],choices=PHASES,
                        help='phases whose inputs passed in an earlier run; they leave no receipts')
    parser.add_argument('--output',type=Path)
    args=parser.parse_args(argv)
    try:
        result=validate(args.artifact_dir,arch=args.arch,machine=args.machine,
                        commit=args.commit,run_id=args.run_id,attempt=args.attempt,
                        unit_shards=args.unit_shards,corpus_shards=args.corpus_shards,
                        reused=args.reused)
        destination=args.output or args.artifact_dir/'aggregate.json'
        destination.parent.mkdir(parents=True,exist_ok=True)
        destination.write_text(json.dumps(result,indent=2)+'\n')
        return 0
    except (OSError, ValueError) as error:
        print(f'ci aggregate: {error}',file=sys.stderr)
        return 1


if __name__ == '__main__': raise SystemExit(main())
