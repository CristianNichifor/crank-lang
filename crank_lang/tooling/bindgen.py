"""crank bindgen: Crank declarations from a C header, read through Clang's JSON syntax tree.

Runs by hand, never during a build (docs/design/interop-design.md section 1.7).
What has no Crank form is left out and named, in the output and on stderr.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import ChainMap
from pathlib import Path

from crank_lang.frontend.field_alignment import MAX_FIELD_ALIGNMENT
from crank_lang.frontend.frontend import RESERVED_DECLARATIONS, _FIXED_SPELLINGS
from crank_lang.integer_types import INTEGER_TYPES, fixed_width

CLANG_FLAGS = ["-Xclang", "-ast-dump=json", "-fsyntax-only"]

# LP64 (x86-64 and AArch64 Linux): long is 64 bits.
_C_WIDTHS = {"char": 8, "short": 16, "int": 32, "long": 64}
SCALARS = {
    **{("signed " if c == "char" else "") + c: fixed_width(bits, True) for c, bits in _C_WIDTHS.items()},
    **{"unsigned " + c: fixed_width(bits, False) for c, bits in _C_WIDTHS.items()},
    "float": "f32", "double": "f64", "_Bool": "bool",
}
# The type of an integer macro: the first that holds it, of these widths and signs.
_MACRO_TYPES = {True: [INTEGER_TYPES[fixed_width(bits, False)] for bits in (32, 64)],
                False: [INTEGER_TYPES[fixed_width(bits, signed)] for bits, signed in ((32, True), (64, True), (64, False))]}
LONG_LONG = {"long long": ("c.LongLong", "i64"), "unsigned long long": ("c.UnsignedLongLong", "u64")}
# What a C name may not be spelled as in Crank: the lexer's words and the names no declaration may take.
RESERVED = frozenset(word for word in _FIXED_SPELLINGS if word[0].isalpha()) | RESERVED_DECLARATIONS
UNSUPPORTED_LAYOUT_ATTRS = {
    "PackedAttr": "packed layout",
    "MaxFieldAlignmentAttr": "packing from #pragma pack",
    "MSStructAttr": "Microsoft struct layout",
    "RandomizeLayoutAttr": "randomized layout",
}


class Unmapped(Exception):
    """A C declaration or type that has no Crank form; the text says which and why."""


def _name(word):
    return word + "_" if word in RESERVED else word


def _layout_attributes(decl, label, *, field=False):
    """Translate a field's explicit numeric alignment and reject unsupported layout attributes."""
    alignment = 0
    for attr in decl.get("inner", []):
        kind = attr.get("kind")
        if kind in UNSUPPORTED_LAYOUT_ATTRS:
            raise Unmapped(f"{label} uses {UNSUPPORTED_LAYOUT_ATTRS[kind]}")
        if kind != "AlignedAttr": continue
        if not field:
            raise Unmapped(f"{label} has an alignment attribute outside a field")
        argument = next(iter(attr.get("inner", [])), {})
        value = argument.get("value") if argument.get("kind") == "ConstantExpr" else None
        if value is None:
            raise Unmapped(f"{label} has no numeric alignment in Clang's tree")
        requested = int(value)
        if requested < 0 or requested & (requested - 1) or requested > MAX_FIELD_ALIGNMENT:
            raise Unmapped(f"{label} has unsupported alignment {requested}; expected a power of two up to {MAX_FIELD_ALIGNMENT}")
        alignment = max(alignment, requested)
    return f"align({alignment}) " if alignment else ""


class Header:
    def __init__(self, tree, main_file, *, macos=False, windows=False):
        self.windows = windows
        self.macos = macos
        self.records, self.typedefs, self.enums, self.order = {}, {}, {}, []
        self.published = {}
        self.pending_emitted = {}
        self.emitted = ChainMap(self.pending_emitted, self.published)
        self.lines, self.skipped, self.pending = [], [], []
        self.pending_names = set()
        current = [None]

        def locate(value):
            # Clang names the file of a location only where it differs from the one before, in print order.
            if isinstance(value, dict):
                if "file" in value and ("line" in value or "offset" in value): current[0] = value["file"]
                for item in value.values(): locate(item)
            elif isinstance(value, list):
                for item in value: locate(item)

        for decl in tree.get("inner", []):
            locate(decl.get("loc"))
            decl["_main"] = current[0] == main_file
            locate({key: item for key, item in decl.items() if key != "loc"})
            kind, name = decl.get("kind"), decl.get("name")
            if kind == "RecordDecl":
                key = name or decl["id"]
                # A later definition replaces a forward declaration; a later forward declaration changes nothing.
                if key not in self.records or decl.get("completeDefinition"):
                    decl["_main"] = decl["_main"] or self.records.get(key, {}).get("_main", False)
                    self.records[key] = decl
            elif kind == "TypedefDecl" and name:
                self.typedefs[name] = decl
            elif kind == "EnumDecl":
                key = name or decl["id"]
                if key not in self.enums or any(item["kind"] == "EnumConstantDecl" for item in decl.get("inner", [])):
                    self.enums[key] = decl
            self.order.append(decl)
        # typedef struct { ... } Name; gives the unnamed record the typedef's name.
        # Every name the header declares, so that an added alias takes none of them.
        self.names = {decl.get("name") for decl in self.order} | {
            item.get("name") for decl in self.order if decl.get("kind") == "EnumDecl" for item in decl.get("inner", [])}
        self.anonymous = {}
        for name, decl in self.typedefs.items():
            for owned in self.tags(decl.get("inner", [])):
                if not owned.get("name"): self.anonymous.setdefault(owned["id"], name)

    @classmethod
    def tags(cls, nodes):
        # The record or enum that a typedef names directly, wherever this Clang version puts it.
        for node in nodes:
            if node.get("kind") == "PointerType": continue
            for key in ("ownedTagDecl", "decl"):
                if node.get(key, {}).get("kind") in ("RecordDecl", "EnumDecl"): yield node[key]
            yield from cls.tags(node.get("inner", []))

    def _const_qualified(self, text):
        """Follow aliases until we know the outermost object's qualifiers."""
        _, star, suffix = text.rpartition("*")
        words = suffix.split()
        if "const" in words: return True
        if star: return False
        name = " ".join(w for w in words if w not in ("volatile", "restrict"))
        return name in self.typedefs and self._const_qualified(self.typedefs[name]["type"]["qualType"])

    # C type text to a Crank type.
    def type(self, text, position, by_pointer=False):
        text = text.strip()
        function = re.fullmatch(r"(.*?)\(\*(?:const)?\)\((.*)\)", text)
        if function:
            if "(" in function[2]: raise Unmapped(f"function pointer '{text}' takes a function pointer")
            result = self.result(function[1], "callback")
            if function[2].endswith("..."): raise Unmapped(f"function pointer '{text}' has variable arguments")
            arguments = [] if function[2].strip() in ("", "void") else [self.type(a, "callback") for a in function[2].split(",")]
            return f"CFn(fn({', '.join(arguments)}) -> {result})"
        array = re.fullmatch(r"(.*?)\[(\d*)\]((?:\[\d+\])*)", text)
        if array:
            if not array[2]: raise Unmapped(f"array '{text}' has no length")
            return f"[{array[2]}]{self.type(array[1] + array[3], 'field')}"
        if text.endswith("*") or re.search(r"\*\s*(const|restrict|volatile|\s)+$", text):
            pointee = re.sub(r"\*\s*(const|restrict|volatile|\s)*$", "", text).strip()
            read_only = self._const_qualified(pointee)
            return f"{'NullablePtr' if read_only else 'NullableMutPtr'}({self.type(pointee, position, by_pointer=True)})"
        words = [w for w in text.split() if w not in ("const", "volatile", "restrict")]
        text = " ".join(words)
        if text == "void":
            if by_pointer: return "c.Opaque"
            raise Unmapped("void is not a value")
        if text == "char":
            if by_pointer: return "c.Char"
            raise Unmapped("plain char is neither i8 nor u8; only a pointer to it maps")
        normal = self.normal(text)
        if self.windows and normal in ("long", "unsigned long"):
            raise Unmapped(f"Windows {normal} is distinct from its 32-bit fixed-width counterpart")
        if self.macos:
            # Darwin uses long long for int64_t. Its unsigned long is
            # size_t, but Crank has no C spelling for signed long there.
            if normal == "long": raise Unmapped("macOS long is distinct from int64_t")
            if normal == "unsigned long": return "usize"
        if normal in SCALARS: return SCALARS[normal]
        if normal in LONG_LONG:
            # Only direct imports can spell c.LongLong. The target probe
            # verifies long long as int64_t on Darwin and Windows only.
            if position == "callback" and not (self.macos or self.windows):
                raise Unmapped(f"Linux {normal} has no exact Crank callback spelling")
            return LONG_LONG[normal][0 if position in ("parameter", "result") and not by_pointer else 1]
        if words[0] in ("struct", "union"):
            if words[0] == "union": raise Unmapped(f"'{text}' is a union")
            return self.record(words[1], by_pointer)
        if words[0] == "enum": return self.enum(words[1])
        if text in self.typedefs:
            decl = self.typedefs[text]
            _layout_attributes(decl, f"typedef {text}")
            if text in self.anonymous.values():
                tag = next(i for i, n in self.anonymous.items() if n == text)
                record = next((r for r in self.records.values() if r["id"] == tag), None)
                if record is None:
                    enum = next((e for e in self.enums.values() if e["id"] == tag), None)
                    if enum is not None: return self.enum_type(enum)
                    raise Unmapped(f"'{text}' is an unnamed union or type that has no Crank form")
                # C has no tag for it; --foreign-header compares such a record under its typedef name.
                return self.record(text, by_pointer, record)
            if self.windows and text in ("int64_t", "uint64_t") and decl["type"]["qualType"] in LONG_LONG:
                return LONG_LONG[decl["type"]["qualType"]][1]
            if text == "size_t": return "usize"
            crank = self.type(decl["type"]["qualType"], position, by_pointer)
            if not decl["_main"] or not self.aliased(text, crank): return crank
            if text not in self.emitted:
                self.emitted[text] = "alias"
                self.pending.append(f"type {_name(text)} = {crank}")
            return _name(text)
        if normal in ("long double", "__int128", "unsigned __int128") or "_Complex" in text:
            raise Unmapped(f"'{text}' has no Crank type")
        raise Unmapped(f"type '{text}' is not known")

    @staticmethod
    def aliased(name, crank):
        # A typedef gets a Crank alias unless it only repeats a tag name or its meaning depends on where it stands.
        return crank != _name(name) and not crank.startswith("c.")

    @staticmethod
    def normal(text):
        words = [w for w in text.split() if w != "int" or text == "int"]
        if words == ["unsigned"] or words == ["unsigned", "int"]: return "unsigned int"
        if "signed" in words and "char" not in words: words = [w for w in words if w != "signed"] or ["int"]
        if words and words[0] == "unsigned" and len(words) > 1: return "unsigned " + " ".join(sorted(words[1:], key=("long".__ne__)))
        return " ".join(words) if words != ["int"] and words else ("int" if words else text)

    def result(self, text, position="result"):
        return "void" if text.strip() == "void" else self.type(text, position)

    def record(self, name, by_pointer, decl=None):
        decl = decl or self.records.get(name)
        if decl is None: raise Unmapped(f"struct {name} is not declared")
        if decl.get("tagUsed") == "union": raise Unmapped(f"'{name}' is a union")
        name = _name(name)
        emitted = self.emitted.get(name)
        # A previous pointer use established a name, not a layout. Every
        # by-value use must still find a definition or be refused below.
        if emitted and (emitted != "opaque" or by_pointer):
            return name
        if not decl.get("completeDefinition") or (by_pointer and not decl["_main"]):
            if not by_pointer: raise Unmapped(f"struct {name} is incomplete and passed by value")
            self.emitted[name] = "opaque"
            self.pending.append(f'extern "C" type {name};')
            return name
        _layout_attributes(decl, f"struct {name}")
        self.emitted[name] = "record"  # set first: a record may point to itself
        fields = []
        for field in decl.get("inner", []):
            if field.get("kind") != "FieldDecl":
                if field.get("kind") in ("RecordDecl", "IndirectFieldDecl"): raise Unmapped(f"struct {name} has an unnamed member")
                continue
            if field.get("isBitfield"): raise Unmapped(f"struct {name} has the bit field '{field.get('name')}'")
            if not field.get("name"): raise Unmapped(f"struct {name} has an unnamed member")
            alignment = _layout_attributes(field, f"field {name}.{field['name']}", field=True)
            fields.append(f"    {alignment}{_name(field['name'])}: {self.type(field['type']['qualType'], 'field')},")
        if not fields: raise Unmapped(f"struct {name} has no fields")
        self.pending.append(f'extern "C" type {name} {{\n' + "\n".join(fields) + "\n}")
        # A record literal needs a name that starts with a capital; the C tag itself cannot change.
        capital = "".join(part[:1].upper() + part[1:] for part in name.split("_") if part)
        if (not name[:1].isupper() and capital and capital not in self.names
                and capital not in self.pending_names and capital not in RESERVED):
            self.pending_names.add(capital)
            self.pending.append(f"type {capital} = {name}")
        return name

    def enum_type(self, decl):
        fixed = decl.get("fixedUnderlyingType", {}).get("qualType")
        if fixed: return self.type(fixed, "field")
        entries = decl.get("inner", [])
        if any(item.get("kind") == "PackedAttr" for item in entries):
            raise Unmapped("a packed enum has no verified integer representation")
        values = [value for _, value in self.constants(decl)]
        if not values: raise Unmapped("an incomplete enum has no verified integer representation")
        signed = self.windows or any(value < 0 for value in values)
        narrow = INTEGER_TYPES[fixed_width(32, signed)]
        if all(narrow.low <= value <= narrow.high for value in values): return narrow.name
        if self.windows:
            raise Unmapped("a Windows enum without an explicit underlying type must fit in int")
        # Clang gives every enumerator of a wide enum its chosen underlying
        # type. Check that the entire range fits that LP64 type before using
        # it in a record, a prototype or even a filtered set of constants.
        wide = INTEGER_TYPES[fixed_width(64, signed)]
        if not all(wide.low <= value <= wide.high for value in values):
            raise Unmapped("enum values cannot be represented together in 64 bits")
        spelling = "long" if signed else "unsigned long"
        if any(item["type"]["qualType"] != spelling for item in entries
               if item.get("kind") == "EnumConstantDecl"):
            raise Unmapped(f"cannot verify {spelling} as the enum's underlying type")
        # On Darwin only unsigned long has an exact Crank spelling (size_t).
        return self.type(spelling, "field")

    def enum(self, name):
        if name not in self.enums: raise Unmapped(f"enum {name} is not declared")
        return self.enum_type(self.enums[name])

    @staticmethod
    def constants(decl):
        value, found = -1, []
        for item in decl.get("inner", []):
            if item.get("kind") != "EnumConstantDecl": continue
            # A wide enum can wrap the folded expression in an implicit
            # conversion. Read only Clang's result, never an operand literal.
            nodes = [node for node in item.get("inner", []) if not node["kind"].endswith("Attr")]
            if nodes:
                expr = nodes[0]
                while expr["kind"] == "ImplicitCastExpr" and expr.get("castKind") == "IntegralCast":
                    expr = expr["inner"][0]
                if "value" not in expr:
                    raise Unmapped(f"the value of enum constant {item['name']} is not in Clang's tree")
                value = int(expr["value"])
            else:
                value += 1
            found.append((item["name"], value))
        return found

    def function(self, decl):
        name = decl["name"]
        if decl.get("variadic"): raise Unmapped("variable arguments (E210)")
        if decl.get("storageClass") == "static" or decl.get("inline"): raise Unmapped("a static or inline function has no symbol to link")
        text = decl["type"]["qualType"]
        depth, split = 0, None
        for index in range(len(text) - 1, -1, -1):  # the parameter list is the last balanced group
            depth += text[index] == ")"; depth -= text[index] == "("
            if depth == 0: split = index; break
        result = self.result(text[:split])
        parameters = [p for p in decl.get("inner", []) if p.get("kind") == "ParmVarDecl"]
        spelled = [f"{_name(p.get('name') or f'a{i}')}: {self.type(p['type']['qualType'], 'parameter')}" for i, p in enumerate(parameters)]
        return f'extern "C" fn {name}({", ".join(spelled)})' + ("" if result == "void" else f" -> {result}") + ";"

    def generate(self, pattern):
        wanted = re.compile(pattern)
        for decl in self.order:
            if not decl["_main"] or decl.get("isImplicit"): continue
            # A skipped declaration may have discovered dependencies that
            # are still needed by later declarations. Commit them with their
            # generated lines only when this declaration is emitted.
            self.pending_emitted.clear()
            self.pending.clear()
            self.pending_names.clear()
            try:
                self.declaration(decl, wanted)
            except Unmapped as failure:
                label = decl.get("name") or self.anonymous.get(decl.get("id"), "(unnamed)")
                self.skipped.append(f"{label}: {failure}")
                self.lines.append(f"// skipped {label}: {failure}")
            else:
                self.published.update(self.pending_emitted)
                self.names.update(self.pending_names)
                self.lines.extend(self.pending)
        # A later by-value use can complete an earlier opaque dependency.
        # Retire the opaque declaration only after the definition is published.
        completed = {f'extern "C" type {name};' for name, kind in self.published.items() if kind == "record"}
        return [line for line in self.lines if line not in completed]

    def declaration(self, decl, wanted):
        kind, name = decl.get("kind"), decl.get("name")
        if kind == "FunctionDecl":
            if not wanted.search(name) or name in self.emitted: return
            line = self.function(decl)
            self.emitted[name] = "fn"
            self.pending.append(line)
        elif kind == "RecordDecl":
            label = name or self.anonymous.get(decl["id"])
            if not label or not wanted.search(label) or self.records.get(name or decl["id"]) is not decl: return
            if decl.get("tagUsed") == "union": raise Unmapped("a union")
            if _name(label) in self.emitted: return
            if not name: _layout_attributes(self.typedefs[label], f"typedef {label}")
            self.record(label, not decl.get("completeDefinition"), decl)
        elif kind == "TypedefDecl":
            if not wanted.search(name) or name in self.anonymous.values() or name in self.emitted: return
            _layout_attributes(decl, f"typedef {name}")
            target = decl["type"]["qualType"]
            words = target.split()
            if words[0] in ("struct", "enum", "union") and len(words) == 2 and words[1] == name: return  # typedef struct X X;
            if words[0] == "struct" and len(words) == 2: self.type(target, "field", by_pointer=True)
            else: self.type(name, "field")
        elif kind == "EnumDecl":
            if self.enums[name or decl["id"]] is not decl: return
            label = name or self.anonymous.get(decl["id"]) or ""
            constants = [(n, v) for n, v in self.constants(decl) if wanted.search(n) or (label and wanted.search(label))]
            crank = self.enum_type(decl)
            self.pending.extend(f"const {_name(n)}: {crank} = {v}" for n, v in constants)


def clang_tree(header, clang, flags):
    command = [clang, *CLANG_FLAGS, *flags, "-x", "c", str(header)]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode != 0:
        raise Unmapped(f"clang cannot read {header}:\n{done.stderr.strip()}")
    return json.loads(done.stdout)


def constants(header, pattern, clang, flags, taken):
    """Object-like macros that the header itself defines and that are one integer, as Crank constants."""
    names = re.findall(r"^[ \t]*#[ \t]*define[ \t]+([A-Za-z_]\w*)(?!\()", header.read_text(errors="replace"), re.M)
    done = subprocess.run([clang, "-dM", "-E", *flags, "-x", "c", str(header)], capture_output=True, text=True)
    if done.returncode != 0: raise Unmapped(f"clang cannot read {header}:\n{done.stderr.strip()}")
    values = dict(re.findall(r"^#define (\w+) (.*)$", done.stdout, re.M))  # what each name means at the end of the header
    wanted, lines, skipped = re.compile(pattern), [], []
    for name in dict.fromkeys(names):
        text = values.get(name, "").strip()
        while text.startswith("(") and text.endswith(")"): text = text[1:-1].strip()
        whole = re.fullmatch(r"(-?)\s*(0[xX][0-9a-fA-F]+|\d+)([uUlL]*)", text)
        real = re.fullmatch(r"-?\s*(\d+\.\d*|\.\d+|\d+(?=[eE]))([eE][-+]?\d+)?([fF]?)", text)
        if not (whole or real) or not wanted.search(name) or _name(name) in taken: continue
        if real:
            # E705: a constant is an integer, bool, str, record or enum.
            skipped.append(f"{name}: a macro that is a floating-point number, and Crank has no constant of type {'f32' if real[3] else 'f64'}")
            continue
        digits = whole[2]
        value = int(digits, 16 if digits[:2].lower() == "0x" else 8 if digits[0] == "0" and len(digits) > 1 else 10)
        value = -value if whole[1] else value
        unsigned = "u" in whole[3].lower()
        kind = next((row.name for row in _MACRO_TYPES[unsigned] if row.low <= value <= row.high), None)
        if kind: lines.append(f"const {_name(name)}: {kind} = {value}")
    return lines + [f"// skipped {line}" for line in skipped], skipped


def shown(path, base):
    # Relative to the folder of the generated file, so the comment is the same on every machine
    # and --check finds the header from wherever it runs.
    path, base = Path(path).resolve(), Path(base).resolve()
    try:
        return os.path.relpath(path, base)
    except ValueError:
        # Windows cannot express a path relative to another drive.
        return str(path)


def included(header, clang, flags):
    """The headers of the project that this one includes, directly or not; -MM leaves out those of the system."""
    from crank_lang.backends.c.native_build import rule_prerequisites
    done = subprocess.run([clang, "-MM", *flags, "-MT", "bindgen", "-x", "c", str(header)],
                          capture_output=True, text=True)
    if done.returncode != 0: raise Unmapped(f"clang cannot read {header}:\n{done.stderr.strip()}")
    if ":" not in done.stdout: raise Unmapped(f"clang returned no dependency rule for {header}")
    paths = rule_prerequisites(done.stdout, [str(header)])
    return sorted({Path(p).resolve() for p in paths} - {Path(header).resolve()})


def _flag_comment(flags):
    """Keep existing bindings byte-identical wherever the old comment round-trips."""
    argv = [*CLANG_FLAGS, *flags]
    text = " ".join(argv)
    if text.split() == argv:
        return f"// flags: {text}"
    return f"// flags-json: {json.dumps(argv)}"


def _saved_flags(saved):
    if "flags-json" not in saved:
        return saved.get("flags", "").split()[len(CLANG_FLAGS):]
    try:
        argv = json.loads(saved["flags-json"])
    except json.JSONDecodeError:
        raise Unmapped("invalid bindgen flags-json comment") from None
    if ("flags" in saved or not isinstance(argv, list) or argv[:len(CLANG_FLAGS)] != CLANG_FLAGS
            or not all(isinstance(arg, str) and "\x00" not in arg for arg in argv)):
        raise Unmapped("invalid bindgen flags-json comment")
    return argv[len(CLANG_FLAGS):]


def _target(clang, flags, experimental_macos):
    """Check the target of the actual AST invocation, including --target and -m flags."""
    done = subprocess.run([clang, *flags, "-print-target-triple"], capture_output=True, text=True)
    if done.returncode:
        raise Unmapped(f"clang cannot determine the target: {done.stderr.strip()}")
    triple = done.stdout.strip()
    macos = bool(re.fullmatch(
        r"(x86_64|arm64|aarch64)-apple-(darwin|macosx?)(?:[0-9]+(?:\.[0-9]+){0,2})?", triple))
    windows = bool(re.fullmatch(r"(x86_64|aarch64)-[^-]+-windows-msvc[0-9.]*", triple))
    if not windows and not (experimental_macos and macos) and not re.match(r"(x86_64|aarch64)-[^-]+-linux", triple):
        raise Unmapped(f"target {triple} is not a supported 64-bit Linux or Windows MSVC target")

    # A triple alone does not establish LP64 (e.g. Linux x32). Ask
    # Clang to verify the C spellings too, without needing a target SDK.
    wide = "long long" if macos or windows else "long"
    size = "unsigned long long" if windows else "unsigned long"
    positive = "int" if windows else "unsigned int"
    probe = f"""
typedef char check_widths[__CHAR_BIT__ == 8 && sizeof(short) == 2 && sizeof(int) == 4 &&
    sizeof(long) == {4 if windows else 8} && sizeof(long long) == 8 && sizeof(void *) == 8 &&
    sizeof(float) == 4 && sizeof(double) == 8 && sizeof(_Bool) == 1 ? 1 : -1];
struct bindgen_layout {{ char first; long long second; }};
typedef char check_layout[__builtin_offsetof(struct bindgen_layout, second) == 8 ? 1 : -1];
struct bindgen_aligned_layout {{ char first; char second __attribute__((__aligned__({MAX_FIELD_ALIGNMENT}))); }};
typedef char check_field_alignment[
    __builtin_offsetof(struct bindgen_aligned_layout, second) == {MAX_FIELD_ALIGNMENT} &&
    __alignof__(struct bindgen_aligned_layout) == {MAX_FIELD_ALIGNMENT} ? 1 : -1];
typedef char check_size[__builtin_types_compatible_p(__SIZE_TYPE__, {size}) ? 1 : -1];
typedef char check_signed[__builtin_types_compatible_p(__INT64_TYPE__, {wide}) ? 1 : -1];
typedef char check_unsigned[__builtin_types_compatible_p(__UINT64_TYPE__, unsigned {wide}) ? 1 : -1];
enum bindgen_positive {{ bindgen_zero }};
typedef char check_enum[__builtin_types_compatible_p(enum bindgen_positive, {positive}) ? 1 : -1];
"""
    if macos:
        probe += """
#if !defined(__MACH__) || !defined(__ENVIRONMENT_MAC_OS_X_VERSION_MIN_REQUIRED__)
#error expected a macOS target
#endif
enum bindgen_wide { bindgen_high = 1ULL << 40 };
typedef char check_wide[__builtin_types_compatible_p(enum bindgen_wide, unsigned long) ? 1 : -1];
"""
    done = subprocess.run([clang, *flags, "-fsyntax-only", "-x", "c", "-"], input=probe,
                          capture_output=True, text=True)
    if done.returncode:
        raise Unmapped(f"cannot verify the {'LLP64' if windows else 'LP64'} ABI for {triple}: {done.stderr.strip()}")
    return triple, macos, windows


def generate(header, pattern=".", clang="clang", flags=(), base=".", *, experimental_macos=False):
    """The text of the binding file and the list of what was left out; base is the folder the file goes to."""
    header = Path(header)
    version = subprocess.run([clang, "--version"], capture_output=True, text=True).stdout.splitlines()
    triple, macos, windows = _target(clang, flags, experimental_macos)
    bindings = Header(clang_tree(header, clang, list(flags)), str(header), macos=macos, windows=windows)
    lines = bindings.generate(pattern)
    macros, unbound = constants(header, pattern, clang, list(flags),
                                {line.split()[1].rstrip(":") for line in lines if line.startswith(("const ", "type "))})
    lines += macros
    provenance = [
        "// Generated by crank bindgen. Do not edit; regenerate and review the difference.",
        f"// header: {shown(header, base)} sha256 {hashlib.sha256(header.read_bytes()).hexdigest()}",
        *(f"// includes: {shown(path, base)} sha256 {hashlib.sha256(path.read_bytes()).hexdigest()}" for path in included(header, clang, list(flags))),
        f"// clang: {version[0] if version else 'unknown'}",
        f"// target: {triple}",
        _flag_comment(flags),
        f"// match: {pattern}",
    ]
    uses_c = any("c." in line for line in lines if not line.startswith("//"))
    body = (['import "base:c"', ""] if uses_c else []) + lines
    return "\n".join(provenance + [""] + body) + "\n", bindings.skipped + unbound


def main(args):
    try:
        if args.check:
            # The saved file says how it was made, and from which header unless another place is given.
            saved = dict(re.findall(r"^// (match|flags|flags-json|header): (.*)$", Path(args.check).read_text(), re.M))
            if "match" not in saved or "header" not in saved: raise Unmapped(f"{args.check} has no bindgen provenance comment")
            args.header = args.header or str(Path(args.check).parent / saved["header"].rsplit(" sha256 ", 1)[0])
            args.match = saved["match"]
            args.clang_flag = _saved_flags(saved)
        if not args.header: raise Unmapped("give a header, or --check FILE.crk")
        re.compile(args.match)
        placed = args.check or args.output
        text, skipped = generate(args.header, args.match, args.clang, args.clang_flag or [], Path(placed).parent if placed else ".")
    except (Unmapped, OSError, re.error) as failure:
        print(f"bindgen: {failure}", file=sys.stderr)
        return 1
    if args.check:
        if Path(args.check).read_text() == text: return 0
        print(f"error[E324]: {args.check} differs from what {args.header} gives now; regenerate it and review the difference", file=sys.stderr)
        return 1
    for line in skipped: print(f"bindgen: skipped {line}", file=sys.stderr)
    if args.output: Path(args.output).write_text(text)
    else: sys.stdout.write(text)
    return 0
