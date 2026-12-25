"""Read the subset of llvm-dwarfdump output produced by Crank debug builds."""
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import struct
import subprocess


def lines(dump):
    directories = dict(re.findall(r'include_directories\[ *(\d+)] = "(.*)"', dump))
    names = {index: str(Path(directories.get(directory, "")) / name)
             for index, name, directory in re.findall(
                 r'file_names\[ *(\d+)]:\s+name: "(.*)"\s+dir_index: (\d+)', dump)}
    for address, line, index, flags in re.findall(
            r'^(0x\w+) +(\d+) +\d+ +(\d+) (.*)$', dump, re.M):
        path = names.get(index, "")
        if path.endswith(".crk") and int(line) and "is_stmt" in flags and "end_sequence" not in flags:
            yield int(address, 16), (path, int(line))


@dataclass
class Entry:
    kind: str
    attrs: dict
    children: list = field(default_factory=list)

    def number(self, name, default=0):
        raw = self.attrs.get(name, "").split(" ")[0]
        return int(raw, 0) if raw.startswith("0x") or raw.isdecimal() else default

    def contains(self, pc):
        return self.number("low_pc", -1) >= 0 and self.number("low_pc") <= pc < self.number("high_pc")

    def active(self, pc):
        yield self
        for child in self.children:
            if child.kind in ("inlined_subroutine", "lexical_block") and child.contains(pc):
                yield from child.active(pc)


def entries(dump):
    stack = []
    sections = re.split(r'^0x([\da-f]+):( +)(DW_TAG_\w+|NULL)\n', dump, flags=re.M)
    for address, indent, tag, body in zip(*[iter(sections[1:])] * 4):
        while stack and len(indent) <= stack[-1][0]:
            stack.pop()
        if tag == "NULL":
            continue
        attrs = {key: value.strip('"') for key, value in re.findall(
            r'^ +DW_AT_(\w+)\s+\((.*?)\)$', body.rstrip(), re.M | re.S)}
        entry = Entry(tag.removeprefix("DW_TAG_"), attrs)
        if stack:
            stack[-1][1].children.append(entry)
        stack.append((len(indent), entry))
        yield int(address, 16), entry


def slot(location, pc):
    if location.startswith("0x"):
        for low, high, expression in re.findall(r'\[(0x\w+), (0x\w+)\): (.*)', location):
            if int(low, 16) <= pc < int(high, 16):
                location = expression
                break
    if match := re.fullmatch(r'DW_OP_WASM_location 0x0 (0x\w+), DW_OP_stack_value', location):
        return int(match[1], 16)


def scalar(ty, raw):
    if raw is None:
        return None
    if ty in ("f32", "f64"):
        return float(raw)
    if ty == "bool":
        return int(raw)
    if re.fullmatch(r'[iu](8|16|32|64|size)', ty):
        width = 64 if ty.endswith("size") else int(ty[1:])
        value = int(raw.removesuffix("n")) % (1 << width)
        if ty.startswith("i") and value >= (1 << (width - 1)):
            value -= 1 << width
        return value


class MemoryValue:
    """Lazy member access. Only the selected payload is ever read."""
    def __init__(self, debug, read, entry, address):
        self.debug, self.read, self.entry, self.address = debug, read, entry, address

    def __getitem__(self, name):
        for member in self.entry.children:
            if member.kind == "member" and member.attrs.get("name") == name:
                return self.debug.memory(self.read, member.number("type"),
                                         self.address + member.number("data_member_location"))
        raise KeyError(name)


class Debug:
    def __init__(self, module, ir):
        tool = shutil.which("llvm-dwarfdump") or shutil.which("llvm-dwarfdump-22")
        if not tool:
            raise ValueError("llvm-dwarfdump required")
        dump = subprocess.check_output([tool, "--debug-info", "--debug-line", module], text=True)
        self.entries = dict(entries(dump))
        self.functions = {e.number("low_pc"): e for e in self.entries.values()
                          if e.kind == "subprogram" and e.number("low_pc", -1) >= 0}
        self.locations = dict(lines(dump))
        self.mapping = ir.get("c_debug", {}).get("functions", {})
        if self.mapping:
            # Clang emits a declaration row before saving the frame pointer.
            for low in self.functions:
                self.locations.pop(low, None)
        self.types = ir.get("c_debug", {}).get("types", {})
        self.sources = {fn["value"]: fn for fn in ir["functions"]}
        if not self.mapping:
            self.align_inline_starts()
        if "c_symbols" in ir and not self.mapping:
            raise ValueError("Rebuild Clang Wasm with debug binding metadata")
        self.starts = sorted(self.functions)
        self.rows = sorted(self.locations)
        if not self.locations:
            raise ValueError("No Crank source lines. Build in debug mode with --dwarf for Direct Wasm")

    def source(self, name, path):
        if name in self.sources and Path(self.sources[name]["file"]).name == Path(path).name:
            return self.sources[name]
        candidates = [fn for key, fn in self.sources.items()
                      if re.sub(r"^m\d+__", "", key) == name and Path(fn["file"]).name == Path(path).name]
        return candidates[0] if len(candidates) == 1 else None

    def align_inline_starts(self):
        # Direct Wasm can place the first callee line on the instructions
        # materializing its arguments. Wait for the DWARF inline scope to open.
        for entry in self.entries.values():
            if entry.kind != "inlined_subroutine":
                continue
            origin = self.entries.get(entry.number("abstract_origin"))
            start = entry.number("low_pc")
            if not origin or start in self.locations:
                continue
            row = max((x for x in self.locations if x < start), default=None)
            if row is None:
                continue
            path, line = self.locations[row]
            source = self.source(origin.attrs.get("name"), path)
            if source and any(item["line"] == line for item in source["children"]):
                self.locations[start] = self.locations.pop(row)

    def memory(self, read, index, address):
        entry = self.entries.get(index)
        if not entry:
            return None
        if entry.kind in ("const_type", "typedef"):
            return self.memory(read, entry.number("type"), address)
        if entry.kind in ("structure_type", "union_type"):
            return MemoryValue(self, read, entry, address)
        size = entry.number("byte_size")
        if entry.kind != "base_type" or size not in (1, 2, 4, 8):
            return None
        raw = read(address=address, size=size)
        if raw is None:
            return None
        data = bytes.fromhex(raw)
        encoding = entry.attrs.get("encoding", "")
        if encoding == "DW_ATE_float":
            return struct.unpack("<f" if size == 4 else "<d", data)[0]
        return int.from_bytes(data, "little", signed=encoding.startswith("DW_ATE_signed"))

    def clang_value(self, read, frame, fn, variable, binding):
        base = slot(fn.attrs.get("frame_base", ""), 0)
        offset = re.fullmatch(r"DW_OP_fbreg ([+-]\d+)", variable.attrs.get("location", ""))
        if base is None or not offset:
            return None
        pointer = read(frame=frame, slot=base)
        if pointer is None:
            return None
        address = (int(pointer) & 0xffffffff) + int(offset[1])
        index = variable.number("type")
        if binding.get("indirect"):
            raw = read(address=address, size=4)
            if raw is None:
                return None
            address = int.from_bytes(bytes.fromhex(raw), "little")
            index = self.entries[index].number("type")
        return self.memory(read, index, address)

    def row(self, pc):
        index = bisect_right(self.rows, pc)
        return self.rows[index - 1] if index else None

    def frames(self, pcs):
        for frame, pc in enumerate(pcs):
            index = bisect_right(self.starts, pc)
            if not index:
                continue
            low = self.starts[index - 1]
            fn = self.functions[low]
            row = self.row(pc)
            if row is None or row < low or not fn.contains(pc):
                continue
            path, line = self.locations[row]
            active = list(fn.active(pc))
            for scope in reversed(active):
                if scope.kind == "lexical_block":
                    continue
                origin = self.entries.get(scope.number("abstract_origin"), scope)
                symbol = origin.attrs.get("name")
                mapping = self.mapping.get(symbol)
                name = mapping["name"] if mapping else symbol
                if mapping or self.source(name, path):
                    yield Frame(self, frame, pc, name, path, line, fn, scope, mapping)
                if scope.kind == "inlined_subroutine":
                    path, line = scope.attrs.get("call_file", path), scope.number("call_line")


class Frame:
    def __init__(self, debug, frame, pc, name, path, line, fn, scope, mapping):
        self.label = f"{name} at {path}:{line}"
        self.debug, self.frame, self.pc, self.fn = debug, frame, pc, fn
        self.mapping = mapping
        self.variables = {}
        by_name = {v.attrs.get("name"): v for block in scope.active(pc)
                   if block is scope or block.kind == "lexical_block"
                   for v in block.children if v.kind in ("variable", "formal_parameter")}
        if mapping:
            # A name of the source can stand for more than one local. The line tells them apart.
            placed = {(v.attrs.get("name"), v.number("decl_line")): v for block in scope.active(pc)
                      if block is scope or block.kind == "lexical_block"
                      for v in block.children if v.kind == "variable"}
            outermost = {v.attrs.get("name"): v for v in scope.children if v.kind in ("variable", "formal_parameter")}
            for binding in mapping["bindings"]:
                if binding["parameter"] or binding["line"] < line:
                    alias = binding.get("c_alias")
                    variable = by_name.get(binding["c_name"]) or alias and (
                        outermost.get(alias) if binding["parameter"] else placed.get((alias, binding["line"])))
                    self.variables[binding["name"]] = binding, variable
        else:
            source = debug.source(name, path)
            for item in source.get("params", []) + source["children"]:
                if item["kind"] == "param" or item["kind"] == "bind" and item["line"] < line:
                    key = item["value"]
                    self.variables[key] = ({"type": item.get("resolved") or item["type"]}, by_name.get(key))

    def lookup(self, name, read):
        if name not in self.variables:
            raise ValueError(f"unknown local {name}")
        binding, variable = self.variables[name]
        ty = binding["type"]
        value = None
        if variable and self.mapping:
            value = self.debug.clang_value(read, self.frame, self.fn, variable, binding)
        elif variable:
            index = slot(variable.attrs.get("location", ""), self.pc)
            if index is not None:
                value = scalar(ty, read(frame=self.frame, slot=index))
        return ty, value
