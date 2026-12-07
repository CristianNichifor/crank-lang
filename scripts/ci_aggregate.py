#!/usr/bin/env python3
"""Fail-closed validation of the three correctness phase receipts."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PHASES=('units','corpus','wasmtime')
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
        result[('fixed-region',backend,'fixed-region-nested.uni')]=calls([('probe',b''),('live',b'')])
    for source, _expected in module.READONLY:
        for backend in backends: result[('readonly',backend,source)]=calls([('__run',b'')])
    read=module.READONLY_INPUT; big=module.big_config()
    schedule=[('__run',b''),('__run',read),('__run',big),('__run',read),('live',b'')]
    for backend in backends:
        result[('readonly',backend,'readonly-input.uni')]=calls(schedule)
    for backend in backends:
        result[('trap',backend,'trap.uni')]=[
            {'export':'ok','args':[],'input_bytes':0,'input_sha256':digest(b''),'round':0},
            {'export':'at','args':[2],'input_bytes':0,'input_sha256':digest(b''),'round':0},
            {'export':'at','args':[3],'input_bytes':0,'input_sha256':digest(b''),'round':0}]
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
        try:
            from conformance import corpus_inventory
            checkout_plan = corpus_inventory(ROOT)
            independent={canonical(value) for value in checkout_plan['operations']}
            if {canonical(value) for value in expected} != {canonical(value) for value in checkout_plan['tasks']}:
                raise ValueError('fixture tasks differ from independent plan')
        except Exception as error:
            raise ValueError(f'corpus: independent inventory planning failed: {error}') from error
        if planned != independent:
            raise ValueError('corpus: operation inventory differs from independent plan')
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


def load_receipt(root, phase):
    paths=sorted(root.rglob(f'{phase}.json'))
    if len(paths) != 1:
        raise ValueError(f'{phase}: expected exactly one receipt, found {len(paths)}')
    try:
        value=json.loads(paths[0].read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f'{phase}: malformed receipt: {error}') from error
    if not isinstance(value,dict):
        raise ValueError(f'{phase}: receipt must be an object')
    missing=[key for key in REQUIRED if key not in value]
    if missing: raise ValueError(f'{phase}: missing fields: {", ".join(missing)}')
    return value


def validate(root, *, arch, machine, commit, run_id, attempt):
    receipts=[load_receipt(root, phase) for phase in PHASES]
    errors=[]
    for expected, receipt in zip(PHASES, receipts):
        label=f'{expected}: '
        if receipt['phase'] != expected: errors.append(label+'wrong phase')
        if receipt['format'] != 'unified.ci-receipt.v1': errors.append(label+'unknown format')
        if receipt['status'] != 'passed' or receipt['completed'] is not True:
            errors.append(label+'not completed successfully')
        if not isinstance(receipt.get('returncode'),int) or receipt['returncode'] != 0:
            errors.append(label+'missing or nonzero return code')
        if receipt.get('post_hashes_verified') is not True:
            errors.append(label+'source post-hash verification missing or failed')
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
    return {'format':'unified.ci-aggregate.v1','arch':arch,'machine':machine,
            'commit':commit,'source_hash':receipts[0]['source_hash'],
            'run_id':run_id,'attempt':attempt,
            'phases':list(PHASES),'status':'passed','completed':True}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact-dir',type=Path,required=True)
    parser.add_argument('--arch',required=True)
    parser.add_argument('--machine',required=True)
    parser.add_argument('--commit',required=True)
    parser.add_argument('--run-id',required=True)
    parser.add_argument('--attempt',required=True)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args(argv)
    try:
        result=validate(args.artifact_dir,arch=args.arch,machine=args.machine,
                        commit=args.commit,run_id=args.run_id,attempt=args.attempt)
        destination=args.output or args.artifact_dir/'aggregate.json'
        destination.parent.mkdir(parents=True,exist_ok=True)
        destination.write_text(json.dumps(result,indent=2)+'\n')
        return 0
    except (OSError, ValueError) as error:
        print(f'ci aggregate: {error}',file=sys.stderr)
        return 1


if __name__ == '__main__': raise SystemExit(main())
