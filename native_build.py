"""Content-addressed, separately compiled native translation units.

The emitter supplies structured module bodies and a common ABI/runtime header.
Only objects with a matching receipt and digest may be reused. Cache entries are
published after successful compilation; linking remains the caller's job.
"""
from compiler_profile import phase
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import shutil
from subprocess import run
from tempfile import NamedTemporaryFile


FORMAT = "unified.native-objects.v1"
TOOL_ENV = ("PATH", "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "OBJC_INCLUDE_PATH",
            "COMPILER_PATH", "GCC_EXEC_PREFIX", "SDKROOT", "MACOSX_DEPLOYMENT_TARGET",
            "SOURCE_DATE_EPOCH")


def digest_file(path):
    digest = sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def content_key(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def write_atomic(path, text):
    """Publish complete text; readers never observe a partial cache receipt."""
    with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def tool_identity(compiler):
    executable = Path(compiler).resolve()
    # One driver trace contains version, target and configuration defaults;
    # avoid two redundant process launches for --version and -dumpmachine.
    driver = run([compiler, "-###", "-x", "c", "-c", "-"], input="", check=True,
                 capture_output=True, text=True, timeout=60).stderr
    return {
        "path": str(executable), "binary": digest_file(executable),
        "version": driver.splitlines()[0] if driver else "",
        "target": next((line.removeprefix("Target: ") for line in driver.splitlines()
                        if line.startswith("Target: ")), ""),
        # Clang's driver trace includes default configuration files/options,
        # target ABI, CPU and resource/include search directories.
        "driver": driver,
        "environment": {name: os.environ.get(name) for name in TOOL_ENV},
    }


def dependency_identity(command, header):
    # Resolve includes on every build, including newly shadowed system headers.
    # The generated bodies contain no includes; this is the complete dependency
    # closure for every unit. -M includes system headers, unlike -MM/-MMD.
    result = run([*command, "-x", "c", "-M", "-MT", "native", str(header)],
                 check=True, capture_output=True, text=True, timeout=60)
    dependencies = shlex.split(result.stdout.split(":", 1)[1].replace("\\\n", ""))
    return [(path, digest_file(path)) for path in sorted(set(dependencies))]


def cached_object_valid(object_path, receipt_path, key):
    try:
        receipt = json.loads(receipt_path.read_text())
        return (receipt["format"] == FORMAT and receipt["key"] == key
                and receipt["object"] == digest_file(object_path))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def lto_link_options(mode):
    if mode not in {"none", "thin", "full"}:
        raise ValueError("native_lto must be none, thin, or full")
    if mode == "none":
        return []
    linker = shutil.which("ld.lld")
    if linker is None:
        raise ValueError("Native LTO requires ld.lld on PATH")
    # LLD selects its flavor from argv[0]. A distro ld.lld alias may point at
    # the generic lld executable, whose basename must not replace the alias.
    return ["-fuse-ld=" + str(Path(linker).absolute())]


def build_objects(emitter, output, command, *, cache_output=None, link_options=()):
    """Compile each source module once, reusing valid content-addressed objects.

    All objects are PIC, so executable and shared links reuse exactly the same
    objects. Runtime state has one definition, while runtime functions/helpers
    retain local linkage. Generic specializations occur once in their defining
    module, as selected by the already-monomorphized IR.
    """
    output = Path(output)
    canonical_cache = output / ".native-cache"
    cache = Path(cache_output) / ".native-cache" if cache_output is not None else canonical_cache
    cache.mkdir(parents=True, exist_ok=True)
    command = [arg for arg in command if not arg.startswith("-fdebug-prefix-map=")]
    command += ["-fPIC", f"-fdebug-prefix-map={canonical_cache}={output}"]
    compile_command = [*command[:-1], f"-fdebug-prefix-map={cache}={output}"]
    header_text = ("#ifdef UNI_NATIVE_RUNTIME\n"
                   '#define UNI_RUNTIME_STORAGE __attribute__((visibility("hidden")))\n'
                   '#else\n#define UNI_RUNTIME_STORAGE extern __attribute__((visibility("hidden")))\n'
                   "#define UNI_RUNTIME_INIT(...)\n#endif\n" + emitter.native_header)
    header = cache / (sha256(header_text.encode()).hexdigest() + ".h")
    if not header.exists() or header.read_text() != header_text:
        write_atomic(header, header_text)
    with phase("native dependencies"):
        dependencies = dependency_identity(compile_command, header)
    # A transactional build reads the persistent cache but writes exclusively to
    # staging. Physical staging paths must not alter content keys or debug info.
    dependencies = [(str(canonical_cache / header.name) if path == str(header) else path, digest)
                    for path, digest in dependencies]
    link_identity = {"options": list(link_options)}
    for option in link_options:
        if option.startswith("-fuse-ld="):
            linker = Path(option.split("=", 1)[1])
            link_identity["linker"] = {"path": str(linker), "resolved_path": str(linker.resolve()),
                                       "binary": digest_file(linker.resolve())}
    with phase("native tool identity"):
        compiler_identity = tool_identity(command[0])
    base = {"format": FORMAT, "command": command, "tool": compiler_identity,
            "link": link_identity, "dependencies": dependencies}
    include = f'#include "{header.name}"\n'
    units = [("runtime", "#define UNI_NATIVE_RUNTIME\n" + include)]
    units += [("module:" + name, include + body)
              for name, body in sorted(emitter.native_modules.items())]
    if emitter.native_entry.strip():
        units.append(("entry", include + emitter.native_entry))
    objects, reports = [], []
    from compiler_profile import active
    for name, source in units:
        key = content_key({"base": base, "name": name, "source": source})
        canonical_object = canonical_cache / (key + ".o")
        reused = cached_object_valid(canonical_object, canonical_cache / (key + ".json"), key)
        object_path, receipt_path = cache / (key + ".o"), cache / (key + ".json")
        if reused:
            object_path = canonical_object
            if active(): active().add_counter("native_objects_reused")
        if not reused:
            source_path = cache / (key + ".c")
            write_atomic(source_path, source)
            with NamedTemporaryFile(dir=cache, suffix=".o", delete=False) as stream:
                temporary = Path(stream.name)
            try:
                with phase("native compilation"):
                    run([*compile_command, "-c", str(source_path), "-o", str(temporary)],
                        check=True, capture_output=True, text=True, timeout=60)
                # Never publish an empty result from a failed/misbehaving tool.
                if not temporary.stat().st_size:
                    raise ValueError("Native compiler produced an empty object")
                object_digest = digest_file(temporary)
                temporary.replace(object_path)
                write_atomic(receipt_path, json.dumps({"format": FORMAT, "key": key,
                                                       "object": object_digest}) + "\n")
            finally:
                temporary.unlink(missing_ok=True)
            if active(): active().add_counter("native_objects_compiled")
        objects.append(object_path)
        reports.append({"module": name, "key": key, "reused": reused,
                        "object": str(canonical_object)})
    write_atomic(cache / "build.json", json.dumps({"format": FORMAT, "command": command,
                 "link": link_identity, "units": reports}, indent=2) + "\n")
    return objects


def publish_cache(staging, output):
    """Publish staged cache files only after all requested builds succeeded."""
    staged = Path(staging) / ".native-cache"
    if not staged.is_dir():
        return
    destination = Path(output) / ".native-cache"
    destination.mkdir(parents=True, exist_ok=True)
    # Publish the summary last, after all newly referenced objects and receipts.
    for path in sorted(staged.iterdir(), key=lambda path: path.name == "build.json"):
        path.replace(destination / path.name)


def foreign_object_inputs(paths):
    """Validate explicit trusted native relocatables without executing tools."""
    import platform
    import stat
    import struct
    import sys
    machines = {"x86_64": (2, 62), "aarch64": (2, 183), "i386": (1, 3),
                "i686": (1, 3), "armv7l": (1, 40), "riscv64": (2, 243)}
    if paths and (not sys.platform.startswith("linux") or platform.machine() not in machines):
        raise ValueError("Foreign objects require a supported Linux native ELF target")
    expected = machines.get(platform.machine())
    inputs = []
    for value in paths:
        invocation = Path(value).absolute()
        resolved = invocation.resolve(strict=True)
        if invocation.suffix != ".o" or not stat.S_ISREG(resolved.stat().st_mode):
            raise ValueError(f"Foreign object must be a regular .o file: {invocation}")
        with resolved.open("rb") as stream:
            header = stream.read(64)
        if (len(header) < 52 or header[:4] != b"\x7fELF" or header[4] not in {1, 2}
                or header[5] not in {1, 2} or header[6] != 1):
            raise ValueError(f"Foreign object must be native ELF ET_REL: {invocation}")
        endian = "<" if header[5] == 1 else ">"
        kind, machine = struct.unpack_from(endian + "HH", header, 16)
        native_endian = 1 if sys.byteorder == "little" else 2
        if kind != 1 or (header[4], machine) != expected or header[5] != native_endian:
            raise ValueError(f"Foreign object must be matching native ELF ET_REL: {invocation}")
        inputs.append({"path": str(invocation), "resolved_path": str(resolved),
                       "sha256": digest_file(resolved)})
    return inputs


def stage_foreign_objects(inputs, staging):
    directory = Path(staging) / "foreign-objects"
    directory.mkdir()
    result = []
    for index, item in enumerate(inputs):
        destination = directory / f"{index:04d}-{item['sha256']}.o"
        shutil.copyfile(item["resolved_path"], destination)
        if digest_file(destination) != item["sha256"]:
            raise ValueError(f"Foreign object changed while staging: {item['path']}")
        destination.chmod(0o444)
        result.append(destination)
    return result


def verify_foreign_inputs(inputs):
    for item in inputs:
        if (str(Path(item["path"]).resolve(strict=True)) != item["resolved_path"]
                or digest_file(item["resolved_path"]) != item["sha256"]):
            raise ValueError(f"Foreign object changed during build: {item['path']}")


def link_tool_identity(command):
    """Record the actual linker selected by the native compiler driver."""
    trace = run([*command, "-###"], check=True, capture_output=True, text=True, timeout=60)
    for line in reversed(trace.stderr.splitlines()):
        if not line.lstrip().startswith('"'):
            continue
        executable = shlex.split(line)[0]
        selected = Path(executable if os.path.isabs(executable) else shutil.which(executable) or executable)
        resolved = selected.resolve(strict=True)
        return {"path": str(selected), "resolved_path": str(resolved), "binary": digest_file(resolved)}
    raise ValueError("Native compiler did not identify its linker")
