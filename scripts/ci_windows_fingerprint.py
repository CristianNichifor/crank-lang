#!/usr/bin/env python3
"""Collect a Windows job's pre-test fingerprint for an offline shadow receipt."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import subprocess
import sys

if __package__:
    from .ci_windows_reuse import JOBS, check_tools, require
else:
    from ci_windows_reuse import JOBS, check_tools, require


# Only these test inputs enter the environment digest. Never serialize the
# entire environment, Git configuration, package URLs, or process output.
ENVIRONMENT = (
    'PATH', 'PATHEXT', 'SystemRoot', 'SystemDrive', 'COMSPEC', 'WINDIR',
    'TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
    'ProgramFiles', 'ProgramFiles(x86)', 'ProgramData', 'PROCESSOR_ARCHITECTURE',
    'PROCESSOR_IDENTIFIER', 'NUMBER_OF_PROCESSORS', 'LANG', 'LC_ALL', 'TZ',
    'CPATH', 'C_INCLUDE_PATH', 'CPLUS_INCLUDE_PATH', 'OBJC_INCLUDE_PATH',
    'COMPILER_PATH', 'GCC_EXEC_PREFIX', 'SDKROOT', 'MACOSX_DEPLOYMENT_TARGET',
    'WindowsSdkDir', 'WindowsSDKVersion', 'UCRTVersion', 'VCToolsInstallDir',
    'INCLUDE', 'LIB', 'LIBPATH', 'CL', '_CL_', 'LINK', '_LINK_',
    'SOURCE_DATE_EPOCH', 'XDG_CACHE_HOME', 'UNI_STRICT_REHASH',
    'UNI_NATIVE_JOBS', 'UNI_COMPILER_PROFILE', 'UNI_ALLOC_PROFILE_OUT',
    'UNI_UNIT_TEST_TIMEOUT_SECONDS', 'UNIFIED_PORT_TESTS', 'PLATFORM_UNIT_SHARD',
    'PYTHONUNBUFFERED', 'PYTHONDONTWRITEBYTECODE', 'PYTHONUTF8', 'PYTHONPATH',
    'PYTHONHOME', 'PYTHONHASHSEED', 'PYTHONIOENCODING', 'PYTHONNOUSERSITE',
    'PYTEST_ADDOPTS', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD', 'PYTEST_PLUGINS',
    'PYTEST_XDIST_AUTO_NUM_WORKERS', 'NODE_OPTIONS', 'NODE_PATH',
    'MSYSTEM', 'MSYS2_ARG_CONV_EXCL', 'MSYS_NO_PATHCONV',
)
COMMANDS = {
    'python': ('python', '--version'), 'node': ('node', '--version'),
    'clang': ('clang', '--version'), 'wasm_ld': ('wasm-ld', '--version'),
    'lld_link': ('lld-link', '--version'), 'git': ('git', '--version'),
    'bash': ('bash', '--version'),
}
FIXED_ENVIRONMENT = {'PYTHONUNBUFFERED': '1', 'PYTHONDONTWRITEBYTECODE': '1',
                     'PYTHONUTF8': '1', 'UNI_UNIT_TEST_TIMEOUT_SECONDS': '1800'}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def digest_json(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii'))


def digest_file(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def selected_environment(environ):
    return {name: environ.get(name) for name in ENVIRONMENT}


def probe(command, root, environ):
    # Version and Git probes need only the test-related environment. Prevent
    # optional Git index writes and avoid forwarding any Actions credentials.
    child_env = {name: value for name, value in selected_environment(environ).items() if value is not None}
    child_env['GIT_OPTIONAL_LOCKS'] = '0'
    return subprocess.check_output(command, cwd=root, env=child_env,
                                   stderr=subprocess.DEVNULL, timeout=60)


def resolve_executable(name, environ):
    path = shutil.which(name, path=environ['PATH'])
    require(path is not None, f'missing executable: {name}')
    executable = Path(path).resolve(strict=True)
    require(executable.suffix.lower() == '.exe' and executable.is_file(), f'invalid executable: {name}')
    return executable


def executable_fingerprint(executable, argument, root, environ):
    before = digest_file(executable)
    version = probe([str(executable), argument], root, environ).strip()
    require(version, 'empty executable version')
    require(before == digest_file(executable), 'executable changed during collection')
    return before + ' ' + sha256(version)


def checkout_fingerprint(root, git, environ):
    head = [str(git), 'rev-parse', '--verify', 'HEAD']
    commit = probe(head, root, environ).decode('ascii').strip()
    require(re.fullmatch(r'[0-9a-f]{40}', commit), 'invalid checked-out commit')
    require(commit == environ['GITHUB_SHA'], 'checked-out commit differs from run')
    status = [str(git), 'status', '--porcelain', '--untracked-files=all']
    require(not probe(status, root, environ), 'checkout is dirty')
    entries = probe([str(git), 'ls-tree', '-r', '-z', '--full-tree', commit], root, environ)
    require(entries.endswith(b'\0'), 'invalid tracked inventory')
    files = []
    paths = set()
    for entry in entries[:-1].split(b'\0'):
        metadata, raw_path = entry.split(b'\t', 1)
        mode, kind, object_id = metadata.decode('ascii').split(' ')
        require(mode in ('100644', '100755') and kind == 'blob' and
                re.fullmatch(r'[0-9a-f]{40}', object_id), 'unsupported tracked file kind')
        name = raw_path.decode('utf-8', errors='strict')
        relative = PurePosixPath(name)
        require(not relative.is_absolute() and relative.as_posix() == name and
                '..' not in relative.parts and ':' not in name and '\\' not in name,
                'invalid tracked file path')
        require(name.casefold() not in paths, 'case-insensitive tracked path collision')
        paths.add(name.casefold())
        path = root.joinpath(*relative.parts)
        resolved = path.resolve(strict=True)
        require(resolved.is_relative_to(root) and resolved == path and path.is_file(),
                'tracked file is missing or redirected')
        files.append((name, mode, digest_file(path)))
    require(files, 'empty tracked inventory')
    require(not probe(status, root, environ), 'checkout changed during collection')
    require(probe(head, root, environ).decode('ascii').strip() == commit, 'HEAD changed during collection')
    return commit, digest_json(sorted(files))


def file_record(path):
    require(path.is_file() and path.absolute() == path.resolve(strict=True), 'missing or redirected file')
    return str(path), digest_file(path)


def package_fingerprint():
    # Hash installed bytes, never trusting the hashes recorded by the installer.
    # Cache files are regenerated locally and may be absent.
    packages = []
    for distribution in importlib.metadata.distributions():
        name, version = distribution.metadata['Name'], distribution.version
        entries = distribution.files
        require(name and version and entries, 'invalid package inventory')
        files = [file_record(Path(os.path.abspath(distribution.locate_file(entry))))
                 for entry in entries if entry.suffix.lower() not in ('.pyc', '.pyo')]
        require(files, 'empty package inventory')
        packages.append((name, version, digest_json(sorted(files))))
    require(packages, 'invalid package inventory')
    return digest_json(sorted(packages))


def windows_inputs(executables, environ):
    sdk = environ.get('WindowsSdkDir') or Path(environ['ProgramFiles(x86)']) / 'Windows Kits' / '10'
    require(Path(sdk).is_absolute(), 'invalid SDK path')
    records = []
    for folder in ('Include', 'Lib'):
        root = Path(sdk) / folder
        require(root.is_dir(), 'missing SDK directory')
        before = len(records)
        # os.walk otherwise silently ignores unreadable subdirectories.
        def failed(error):
            raise error

        for directory, children, names in os.walk(root, onerror=failed):
            for child in children:
                path = Path(directory) / child
                require(path.resolve(strict=True) == path, 'redirected SDK directory')
            records.extend(file_record(Path(directory) / name) for name in names)
        require(len(records) > before, 'empty SDK directory')
    for directory in {path.parent for path in executables.values()}:
        records.extend(file_record(path) for path in directory.iterdir() if path.suffix.lower() == '.dll')
    system = Path(environ['SystemRoot']) / 'System32'
    for name in ('kernel32.dll', 'ntdll.dll', 'ucrtbase.dll'):
        records.append(file_record(system / name))
    return digest_json(sorted(records))


def collect(root, job, environ):
    require(sys.platform == 'win32' and environ.get('RUNNER_OS') == 'Windows' and
            environ.get('RUNNER_ARCH') == 'X64', 'unsupported runner')
    require(job in JOBS, 'unknown Windows job')
    for name, expected in FIXED_ENVIRONMENT.items():
        require(environ.get(name) == expected, f'unexpected test setting: {name}')
    expected_shard = job.split()[1] if job.startswith('units ') else None
    require(environ.get('PLATFORM_UNIT_SHARD') == expected_shard, 'shard environment differs')
    require(re.fullmatch(r'[1-9][0-9]*', environ.get('GITHUB_RUN_ID', '')) and
            environ.get('GITHUB_RUN_ATTEMPT') == '1', 'invalid run identity')
    require(re.fullmatch(r'[0-9a-f]{40}', environ.get('GITHUB_SHA', '')), 'invalid run commit')
    image = environ.get('ImageOS', '')
    image_version = environ.get('ImageVersion', '')
    windows_version = platform.version()
    require(re.fullmatch(r'win(?:dows)?[0-9]+', image, re.IGNORECASE) and
            re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', image_version) and
            re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', windows_version), 'invalid Windows image identity')
    root = root.resolve(strict=True)
    executables = {key: resolve_executable(command[0], environ) for key, command in COMMANDS.items()}
    require(executables['python'] == Path(sys.executable).resolve(strict=True), 'Python executable differs')
    commit, checkout_digest = checkout_fingerprint(root, executables['git'], environ)
    tools = {key: executable_fingerprint(executables[key], command[1], root, environ)
             for key, command in COMMANDS.items()}
    cpu_count = os.cpu_count()
    require(cpu_count is not None and cpu_count > 0, 'unknown CPU count')
    tools.update(image_os=image, image_version=image_version, runner_arch='X64',
                 windows_version=windows_version, pip_freeze=package_fingerprint(),
                 checkout_digest=checkout_digest,
                 environment_digest=digest_json({'environment': selected_environment(environ), 'cpu_count': cpu_count,
                                                 'windows_inputs': windows_inputs(executables, environ)}))
    check_tools(tools)
    return {'format': 'crank.windows-fingerprint.v1', 'run_id': int(environ['GITHUB_RUN_ID']),
            'attempt': 1, 'commit': commit, 'job': job, 'tools': tools}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--job', choices=JOBS, required=True)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        receipt = collect(args.root, args.job, os.environ)
        # Refuse to overwrite an older receipt. A failed collection emits no
        # new fingerprint, and an existing receipt cannot imply fresh success.
        with args.output.open('x', encoding='utf-8') as output:
            json.dump(receipt, output, indent=2)
            output.write('\n')
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        parser.exit(1, 'Windows fingerprint collection failed; test afresh.\n')


if __name__ == '__main__':
    main()
