"""crank sbom: the bill of materials of a project, as SPDX 2.3 or CycloneDX 1.5 JSON.

It lists the package with its own source files, which no lock pins, each named
root of crank.lock with the SHA-1 and SHA-256 of every file, the compiler identity that pins base: and core:, and the places of
"crank report unsafe". Nothing in it depends on the clock or the machine, so
the same sources give the same bytes; SOURCE_DATE_EPOCH sets the SPDX date.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

FORMATS = ("spdx", "cyclonedx")
TOOL = "crank"


def gather(path, target=None, linked=()):
    """What both formats print: (name, compiler identity, {root: lock entry}, places with files below the project,
    {path: (SHA-1, SHA-256)} of the source files of the project, which no lock pins,
    the same of the base: and core: files the program read, by "folder/path")."""
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.lockfile import LockError
    path = Path(path)
    entry = path / "main.crk" if path.is_dir() else path
    try: return _gather(entry, target, linked)
    except Fault as error:  # of crank.toml
        raise LockError("\n".join(d.render(entry.read_text(), str(entry)) for d in error.diagnostics)) from None


def _gather(entry, target, linked):
    from crank_lang.frontend.lockfile import (
        LockError, compiler_identity, lock_place, pinned_roots, read_lock, read_package,
        relative_root, root_files, tree_digest,
    )
    from crank_lang.frontend.modules import compile_path, named_collections
    from crank_lang.tooling.unsafe_report import collect
    if not entry.is_file(): raise LockError(f"{entry} is not a source file")
    project, lock, config = lock_place(entry)
    package = read_package(config) if config is not None else None
    name = package.name if package is not None and package.name else project.name
    if not lock.is_file(): raise LockError(f"{lock} is missing; run crank lock")
    roots = read_lock(lock)
    # SPDX wants a SHA-1 of each file, which the lock does not hold.
    # Resolve collections exactly as the build does. A lock path is a hint
    # from the machine that wrote it, and can still point to a stale copy.
    locations = {}
    configured = pinned_roots(named_collections(entry))
    for root, locked in roots.items():
        folder = configured.get(root)
        if folder is None: raise LockError(f"no configured directory for locked root {root}")
        locations[root] = folder
        locked["path"] = relative_root(folder, project)
        from crank_lang.frontend.c_inputs import read_inputs
        locked["c_inputs"] = found = read_inputs(folder)
        if found is not None:
            from crank_lang.backends.c.c_input_objects import replaced_in
            locked["replaced"] = replaced_in(folder, found)
        if (dict(found.digests) if found is not None else {}) != locked["inputs"]:
            raise LockError(f"the C inputs of {root} differ from crank.lock; run crank lock and review the change")
        locked["files"] = {**locked["files"], **locked["inputs"]}
        locked["sha1"] = _sha1_files(folder, locked["files"], f"{root}:")
        tree = tree_digest(locked["files"])
        if locked["tree"] is not None and locked["tree"] != tree:
            raise LockError(f"root {root} tree differs from its file list in crank.lock; run crank lock")
        locked["tree"] = tree
    # A root below the project folder is listed under its own name.
    inside = [folder for folder in locations.values() if project in folder.parents]
    own = {}
    for relative, digest in root_files(project).items():
        file = project / relative
        if any(folder == file.parent or folder in file.parents for folder in inside): continue
        own[relative] = hashlib.sha1(file.read_bytes()).hexdigest(), digest
    _, checker, diagnostics, sources = compile_path(str(entry), target=target)
    if diagnostics: raise LockError("\n".join(d.render(entry.read_text(), str(entry)) for d in diagnostics))
    places = []
    for place in collect(checker, linked)["places"]:
        file = place["file"]
        if place["line"]:
            try:
                file = Path(os.path.relpath(file, project)).as_posix()
            except ValueError:
                from crank_lang.frontend.lockfile import pinned_owner
                owner = pinned_owner(Path(file), locations, project)
                if owner is None: raise LockError("cannot identify the root of an unsafe place") from None
                file = f"{owner[0]}:{owner[1]}"
        places.append({**place, "file": file})
    from crank_lang.frontend.lockfile import bytes_digest
    from crank_lang.frontend.modules import BUNDLED_CORE
    bundled = {}
    for source in sorted(sources):
        file = Path(source)
        for folder in (BUNDLED_CORE.parent / "base", BUNDLED_CORE):
            if folder in file.parents and file.is_file():
                data = file.read_bytes()
                bundled[f"{folder.name}/{file.relative_to(folder).as_posix()}"] = hashlib.sha1(data).hexdigest(), bytes_digest(data)
    return name, compiler_identity(), roots, places, own, bundled


def _sha1_files(folder, files, label):
    """{path: SHA-1} of the files of one root, read from disk and checked against their SHA-256."""
    from crank_lang.frontend.lockfile import LockError, bytes_digest
    found = {}
    for path, digest in sorted(files.items()):
        try: data = (folder / path).read_bytes()
        except OSError: raise LockError(f"{label}{path} is in crank.lock and cannot be read; run crank lock") from None
        if bytes_digest(data) != digest: raise LockError(f"{label}{path} differs from crank.lock; run crank lock")
        found[path] = hashlib.sha1(data).hexdigest()
    return found


def verification_code(sha1s):
    """The SPDX package verification code: the SHA-1 of the sorted SHA-1 values of the files."""
    return hashlib.sha1("".join(sorted(sha1s)).encode("ascii")).hexdigest()


def _checksums(sha1, sha256):
    return [{"algorithm": "SHA1", "checksumValue": sha1}, {"algorithm": "SHA256", "checksumValue": _hex(sha256)}]


def place_text(place):
    """One place as a single line, the form of an annotation or a property value."""
    symbol = f" {place['symbol']}" if "symbol" in place else ""
    allowed = "allowed" if place["allowed"] else "not allowed"
    # A linked input has no line: its place is the option that names it.
    where = f"{place['kind']}{symbol} at {place['file']}:{place['line']}" if place["line"] else f"--{place['kind']} {place['file']}"
    return f"{where} in {place['package']}; {allowed}; permission: {place['permission'] or 'none'}"


def _c_inputs(root, entry):
    """(reference, name, version, license, digest or None, description) of each C input of a root. A system
    library has no digest: the system updates its file, and the document must not depend on this machine."""
    if entry["c_inputs"] is None: return []
    return [*((f"system-{item.name}", item.name, item.version, item.license, None, f"C input of {root}: {item.text()}") for item in entry["c_inputs"].systems),
            *((f"file-{item.path}", item.path, item.version, item.license, entry["inputs"].get(item.path), f"C input of {root}: {item.text()}"
               + (f"; replaces in the C library: {', '.join(names)}" if (names := entry["replaced"][item.path]) else ""))
              for item in entry["c_inputs"].files)]


def _hex(digest):
    return (digest or "").removeprefix("sha256:").removeprefix("crank sha256:")


def _identity(name, compiler, roots, places, own, bundled):
    """Identify the material in the report, independently of its rendering and creation date."""
    libraries = {root: (entry["tree"], entry["path"], entry["origin"]) for root, entry in roots.items()}
    material = [name, compiler, libraries, [place_text(place) for place in places], own, bundled]
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _date():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(os.environ.get("SOURCE_DATE_EPOCH", "0"))))


NOT_LOCKED = "not locked: crank.lock does not pin the project; hashed when this document was written"


def spdx(name, compiler, roots, places, own, bundled):
    identity, date = _identity(name, compiler, roots, places, own, bundled), _date()
    # Normalization maps a/b.crk and a_b.crk to the same spelling. Allocate
    # once in sorted traversal order and reuse that ID in every relationship.
    used = {}
    def ref(*parts):
        base = "SPDXRef-" + re.sub(r"[^A-Za-z0-9.-]+", "-", "-".join(parts))
        candidate = base
        while candidate in used:
            used[base] += 1
            candidate = f"{base}-{used[base]}"
        used[candidate] = 1
        return candidate

    main, tool = ref("Package", name), ref("Compiler")
    packages = [{"SPDXID": main, "name": name, "downloadLocation": "NOASSERTION", "filesAnalyzed": True,
                 "packageVerificationCode": {"packageVerificationCodeValue": verification_code(sha1 for sha1, _ in own.values())},
                 "primaryPackagePurpose": "APPLICATION"},
                {"SPDXID": tool, "name": TOOL, "downloadLocation": "NOASSERTION", "filesAnalyzed": bool(bundled),
                 **({"packageVerificationCode": {"packageVerificationCodeValue": verification_code(sha1 for sha1, _ in bundled.values())}} if bundled else {}),
                 "comment": "The compiler with base: and core:; the checksum is over all their sources, the files are those this program read.",
                 "checksums": [{"algorithm": "SHA256", "checksumValue": _hex(compiler)}]}]
    files, relationships = [], [{"spdxElementId": "SPDXRef-DOCUMENT", "relationshipType": "DESCRIBES", "relatedSpdxElement": main},
                                {"spdxElementId": tool, "relationshipType": "BUILD_TOOL_OF", "relatedSpdxElement": main}]
    for path, (sha1, digest) in sorted(own.items()):
        file = ref("File", "project", path)
        files.append({"SPDXID": file, "fileName": f"./project/{path}", "checksums": _checksums(sha1, digest), "comment": NOT_LOCKED})
        relationships.append({"spdxElementId": main, "relationshipType": "CONTAINS", "relatedSpdxElement": file})
    for path, (sha1, digest) in sorted(bundled.items()):
        file = ref("File", "compiler", path)
        files.append({"SPDXID": file, "fileName": f"./{path}", "checksums": _checksums(sha1, digest)})
        relationships.append({"spdxElementId": tool, "relationshipType": "CONTAINS", "relatedSpdxElement": file})
    for root, entry in sorted(roots.items()):
        package = ref("Root", root)
        packages.append({"SPDXID": package, "name": root, "downloadLocation": entry["origin"] or "NOASSERTION", "filesAnalyzed": True,
                         "packageVerificationCode": {"packageVerificationCodeValue": verification_code(entry["sha1"].values())},
                         "sourceInfo": f"named root {root}" + (f" at {entry['path']}" if entry["path"] else ""),
                         "checksums": [{"algorithm": "SHA256", "checksumValue": _hex(entry["tree"])}]})
        relationships.append({"spdxElementId": main, "relationshipType": "DEPENDS_ON", "relatedSpdxElement": package})
        for path, digest in sorted(entry["files"].items()):
            file = ref("File", root, path)
            files.append({"SPDXID": file, "fileName": f"./{root}/{path}", "checksums": _checksums(entry["sha1"][path], digest)})
            relationships.append({"spdxElementId": package, "relationshipType": "CONTAINS", "relatedSpdxElement": file})
        for reference, title, version, license, digest, words in _c_inputs(root, entry):
            brought = ref("CInput", root, reference)
            packages.append({"SPDXID": brought, "name": title, "versionInfo": version, "downloadLocation": "NOASSERTION", "filesAnalyzed": False,
                             "licenseDeclared": "NOASSERTION", "licenseComments": f"The library names the license {license}.", "comment": words,
                             **({"checksums": [{"algorithm": "SHA256", "checksumValue": _hex(digest)}]} if digest else {})})
            relationships.append({"spdxElementId": package, "relationshipType": "DEPENDS_ON", "relatedSpdxElement": brought})
    return {"spdxVersion": "SPDX-2.3", "dataLicense": "CC0-1.0", "SPDXID": "SPDXRef-DOCUMENT", "name": name,
            "documentNamespace": f"https://spdx.org/spdxdocs/{TOOL}-{name}-{identity}",
            "creationInfo": {"created": date, "creators": [f"Tool: {TOOL}"], "comment": compiler},
            "packages": packages, "files": files, "relationships": relationships,
            "annotations": [{"annotationDate": date, "annotationType": "OTHER", "annotator": f"Tool: {TOOL}",
                             "comment": "crank:unsafe " + place_text(place)} for place in places]}


def cyclonedx(name, compiler, roots, places, own, bundled):
    main = f"package:{name}"
    components = [{"type": "application", "bom-ref": "compiler", "name": TOOL, "hashes": [{"alg": "SHA-256", "content": _hex(compiler)}],
                   "components": [{"type": "file", "bom-ref": f"compiler:{path}", "name": path,
                                   "hashes": [{"alg": "SHA-1", "content": sha1}, {"alg": "SHA-256", "content": _hex(digest)}]}
                                  for path, (sha1, digest) in sorted(bundled.items())]}]
    for root, entry in sorted(roots.items()):
        component = {"type": "library", "bom-ref": f"root:{root}", "name": root,
                     "hashes": [{"alg": "SHA-256", "content": _hex(entry["tree"])}],
                     "properties": [{"name": "crank:root:path", "value": entry["path"] or ""}],
                     "components": [{"type": "file", "bom-ref": f"root:{root}/{path}", "name": path,
                                     "hashes": [{"alg": "SHA-1", "content": entry["sha1"][path]}, {"alg": "SHA-256", "content": _hex(digest)}]}
                                    for path, digest in sorted(entry["files"].items())]}
        if entry["origin"]: component["externalReferences"] = [{"type": "distribution", "url": entry["origin"]}]
        components.append(component)
        for reference, title, version, license, digest, words in _c_inputs(root, entry):
            components.append({"type": "library", "bom-ref": f"c-input:{root}/{reference}", "name": title, "version": version,
                               "description": words, "licenses": [{"license": {"name": license}}],
                               **({"hashes": [{"alg": "SHA-256", "content": _hex(digest)}]} if digest else {})})
    return {"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
            "serialNumber": "urn:uuid:" + str(uuid.UUID(_identity(name, compiler, roots, places, own, bundled)[:32])),
            "metadata": {"tools": [{"name": TOOL, "hashes": [{"alg": "SHA-256", "content": _hex(compiler)}]}],
                         "component": {"type": "application", "bom-ref": main, "name": name, "components": [
                             {"type": "file", "bom-ref": f"project:{path}", "name": path,
                              "hashes": [{"alg": "SHA-1", "content": sha1}, {"alg": "SHA-256", "content": _hex(digest)}],
                              "properties": [{"name": "crank:locked", "value": "false"}]}
                             for path, (sha1, digest) in sorted(own.items())]},
                         "properties": [{"name": "crank:compiler", "value": compiler}]},
            "components": components,
            "dependencies": [{"ref": main, "dependsOn": [f"root:{root}" for root in sorted(roots)]},
                             *({"ref": f"root:{root}", "dependsOn": [f"c-input:{root}/{item[0]}" for item in brought]}
                               for root, entry in sorted(roots.items()) if (brought := _c_inputs(root, entry)))],
            "properties": [{"name": "crank:unsafe", "value": place_text(place)} for place in places]}


def sbom_text(path, format="spdx", target=None, linked=()):
    """The document as text: sorted keys and a final newline, so it is byte-stable."""
    document = {"spdx": spdx, "cyclonedx": cyclonedx}[format](*gather(path, target, linked))
    from crank_lang.frontend.lockfile import plain
    return "\n".join(plain(line, in_json=True) for line in json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False).split("\n")) + "\n"


def sbom_command(path, format="spdx", target=None, linked=()):
    """crank sbom: print the document; 2 when the project has no lock or does not check."""
    from crank_lang.frontend.lockfile import LockError
    from crank_lang.frontend.modules import ConfigError
    try: sys.stdout.write(sbom_text(path, format, target, linked))
    except (ConfigError, LockError, OSError, UnicodeDecodeError, ValueError) as error:
        print(f"crank sbom: {error}", file=sys.stderr)
        return 2
    return 0
