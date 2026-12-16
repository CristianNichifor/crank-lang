"""crank sbom: the bill of materials of a project, as SPDX 2.3 or CycloneDX 1.5 JSON.

It lists the package, each named root of crank.lock with the SHA-256 of every
file, the compiler identity that pins base: and core:, and the places of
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


def gather(path, target=None):
    """What both formats print: (name, compiler identity, {root: lock entry}, places with files below the project)."""
    from crank_lang.frontend.lockfile import LockError, compiler_identity, lock_place, read_lock, read_package
    from crank_lang.frontend.modules import compile_path
    from crank_lang.tooling.unsafe_report import collect
    path = Path(path)
    entry = path / "main.crk" if path.is_dir() else path
    if not entry.is_file(): raise LockError(f"{entry} is not a source file")
    project, lock, config = lock_place(entry)
    package = read_package(config) if config is not None else None
    name = package.name if package is not None and package.name else project.name
    if not lock.is_file(): raise LockError(f"{lock} is missing; run crank lock")
    roots = read_lock(lock)
    _, checker, diagnostics, _ = compile_path(str(entry), target=target)
    if diagnostics: raise LockError("\n".join(d.render(entry.read_text(), str(entry)) for d in diagnostics))
    places = []
    for place in collect(checker)["places"]:
        file = Path(os.path.relpath(place["file"], project)).as_posix() if place["line"] else place["file"]
        places.append({**place, "file": file})
    return name, compiler_identity(), roots, places


def place_text(place):
    """One place as a single line, the form of an annotation or a property value."""
    symbol = f" {place['symbol']}" if "symbol" in place else ""
    allowed = "allowed" if place["allowed"] else "not allowed"
    return f"{place['kind']}{symbol} at {place['file']}:{place['line']} in {place['package']}; {allowed}; permission: {place['permission'] or 'none'}"


def _hex(digest):
    return (digest or "").removeprefix("sha256:").removeprefix("crank sha256:")


def _identity(name, compiler, roots):
    """A digest of everything the document lists, for its namespace or serial number."""
    lines = [name, compiler, *(f"{root}\t{entry['tree']}" for root, entry in sorted(roots.items()))]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _date():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(os.environ.get("SOURCE_DATE_EPOCH", "0"))))


def _ref(*parts):
    return "SPDXRef-" + re.sub(r"[^A-Za-z0-9.-]+", "-", "-".join(parts))


def spdx(name, compiler, roots, places):
    identity, date = _identity(name, compiler, roots), _date()
    main, tool = _ref("Package", name), _ref("Compiler")
    packages = [{"SPDXID": main, "name": name, "downloadLocation": "NOASSERTION", "filesAnalyzed": False,
                 "primaryPackagePurpose": "APPLICATION"},
                {"SPDXID": tool, "name": TOOL, "downloadLocation": "NOASSERTION", "filesAnalyzed": False,
                 "comment": "The compiler with base: and core:; the checksum is over their sources.",
                 "checksums": [{"algorithm": "SHA256", "checksumValue": _hex(compiler)}]}]
    files, relationships = [], [{"spdxElementId": "SPDXRef-DOCUMENT", "relationshipType": "DESCRIBES", "relatedSpdxElement": main},
                                {"spdxElementId": tool, "relationshipType": "BUILD_TOOL_OF", "relatedSpdxElement": main}]
    for root, entry in sorted(roots.items()):
        package = _ref("Root", root)
        packages.append({"SPDXID": package, "name": root, "downloadLocation": entry["origin"] or "NOASSERTION", "filesAnalyzed": False,
                         "sourceInfo": f"named root {root} at {entry['path']}",
                         "checksums": [{"algorithm": "SHA256", "checksumValue": _hex(entry["tree"])}]})
        relationships.append({"spdxElementId": main, "relationshipType": "DEPENDS_ON", "relatedSpdxElement": package})
        for path, digest in sorted(entry["files"].items()):
            file = _ref("File", root, path)
            files.append({"SPDXID": file, "fileName": f"./{root}/{path}", "checksums": [{"algorithm": "SHA256", "checksumValue": _hex(digest)}]})
            relationships.append({"spdxElementId": package, "relationshipType": "CONTAINS", "relatedSpdxElement": file})
    return {"spdxVersion": "SPDX-2.3", "dataLicense": "CC0-1.0", "SPDXID": "SPDXRef-DOCUMENT", "name": name,
            "documentNamespace": f"https://spdx.org/spdxdocs/{TOOL}-{name}-{identity}",
            "creationInfo": {"created": date, "creators": [f"Tool: {TOOL}"], "comment": compiler},
            "packages": packages, "files": files, "relationships": relationships,
            "annotations": [{"annotationDate": date, "annotationType": "OTHER", "annotator": f"Tool: {TOOL}",
                             "comment": "crank:unsafe " + place_text(place)} for place in places]}


def cyclonedx(name, compiler, roots, places):
    main = f"package:{name}"
    components = []
    for root, entry in sorted(roots.items()):
        component = {"type": "library", "bom-ref": f"root:{root}", "name": root,
                     "hashes": [{"alg": "SHA-256", "content": _hex(entry["tree"])}],
                     "properties": [{"name": "crank:root:path", "value": entry["path"] or ""}],
                     "components": [{"type": "file", "bom-ref": f"root:{root}/{path}", "name": path,
                                     "hashes": [{"alg": "SHA-256", "content": _hex(digest)}]}
                                    for path, digest in sorted(entry["files"].items())]}
        if entry["origin"]: component["externalReferences"] = [{"type": "distribution", "url": entry["origin"]}]
        components.append(component)
    return {"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
            "serialNumber": "urn:uuid:" + str(uuid.UUID(_identity(name, compiler, roots)[:32])),
            "metadata": {"tools": [{"name": TOOL, "hashes": [{"alg": "SHA-256", "content": _hex(compiler)}]}],
                         "component": {"type": "application", "bom-ref": main, "name": name},
                         "properties": [{"name": "crank:compiler", "value": compiler}]},
            "components": components,
            "dependencies": [{"ref": main, "dependsOn": [f"root:{root}" for root in sorted(roots)]}],
            "properties": [{"name": "crank:unsafe", "value": place_text(place)} for place in places]}


def sbom_text(path, format="spdx", target=None):
    """The document as text: sorted keys and a final newline, so it is byte-stable."""
    document = {"spdx": spdx, "cyclonedx": cyclonedx}[format](*gather(path, target))
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def sbom_command(path, format="spdx", target=None):
    """crank sbom: print the document; 2 when the project has no lock or does not check."""
    from crank_lang.frontend.lockfile import LockError
    from crank_lang.frontend.modules import ConfigError
    try: sys.stdout.write(sbom_text(path, format, target))
    except (ConfigError, LockError, OSError, UnicodeDecodeError, ValueError) as error:
        print(f"crank sbom: {error}", file=sys.stderr)
        return 2
    return 0
