"""Source in GDB with a native debug executable and its module.ir.json."""

import itertools
import json
from pathlib import Path
import sys

import gdb
from gdb.FrameDecorator import FrameDecorator
import gdb.printing

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from crank_lang.debug_inspect import element_type, inspect_value, render_value
finally:
    sys.path.pop(0)

SHOWN_ELEMENTS, SHOWN_BYTES = 16, 200
loaded = {}  # path of module.ir.json -> (its time, its debug information)


def debug_info():
    program = gdb.current_progspace().filename
    if not program:
        raise gdb.GdbError("Load a Crank native executable first")
    path = Path(program).with_name("module.ir.json")
    try:
        changed = path.stat().st_mtime_ns
        if loaded.get(path, (None,))[0] != changed:
            loaded[path] = changed, json.loads(path.read_text(encoding="utf-8"))["c_debug"]
        return loaded[path][1]
    except (OSError, ValueError, KeyError) as error:
        raise gdb.GdbError(f"Expected Crank debug information in {path}") from error


def quiet_debug_info():
    """For what GDB calls on its own: no Crank program, nothing to change."""
    try:
        return debug_info()
    except gdb.GdbError:
        return {"functions": {}, "types": {}}


def binding_symbol(frame, binding):
    """The C variable of a binding where its lexical block is open, else None."""
    block = frame.block()
    while block:
        for symbol in block:
            if not (symbol.is_variable or symbol.is_argument):
                continue
            if symbol.name == binding["c_name"]:
                return symbol
            # Several locals can carry one source name. The line tells them
            # apart; a parameter lives in the outermost block alone.
            if symbol.name == binding.get("c_alias") and (
                    block.function if binding["parameter"] else symbol.line == binding["line"]):
                return symbol
        if block.function:
            return None
        block = block.superblock
    return None


def visible_bindings(frame, function):
    """(binding, value or None) of each Crank binding that has run, innermost first."""
    # Clang can expose stack slots before their initializing statement runs.
    # Require both a preceding declaration and a visible lexical block.
    line = frame.find_sal().line
    for binding in reversed(function["bindings"]):
        if not binding["parameter"] and binding["line"] >= line:
            continue
        if not binding["c_name"]:
            yield binding, None
            continue
        symbol = binding_symbol(frame, binding)
        if symbol is None:
            continue  # outside this block
        value = symbol.value(frame)
        if value.is_optimized_out:
            value = None
        elif binding["indirect"]:
            value = value.dereference()
        yield binding, value


def lookup_binding(frame, function, source_name):
    for binding, value in visible_bindings(frame, function):
        if binding["name"] == source_name:
            return binding["type"], value
    raise ValueError(f"No visible Crank binding named {source_name}")


def shown_bindings(frame, function, parameter):
    """The bindings that a name reaches, in the order of the source."""
    found = {}
    for binding, value in visible_bindings(frame, function):
        found.setdefault(binding["name"], (binding, value))
    return [pair for pair in reversed(found.values()) if pair[0]["parameter"] == parameter]


def contents(ty, value, render):
    """Read the text or the first elements of a view. Nothing here runs guest code."""
    try:
        if ty == "str":
            size = int(value["len"])
            text = bytes(gdb.selected_inferior().read_memory(value["data"], min(size, SHOWN_BYTES))) if size else b""
            return json.dumps(text.decode("utf-8", "replace"), ensure_ascii=False) + "..." * (size > SHOWN_BYTES)
        if ty.startswith("ref "):  # a reference field: show what it refers to
            return render(ty[4:], value.dereference()) if int(value) else None
        element = element_type(ty)
        if element is None:
            return None
        if ty.startswith("[") and ty[1] != "]":
            size = int(ty[1:ty.index("]")])
        else:
            size = int(value["len"])
        data = value["data"]
        shown = [render(element, data[index]) for index in range(min(size, SHOWN_ELEMENTS))]
        return f"[{', '.join(shown + ['...'] * (size > SHOWN_ELEMENTS))}]"
    except gdb.MemoryError:
        return "<unreadable>"


def render(ty, value, types):
    try:
        return render_value(ty, value, types, contents)
    except (ValueError, gdb.MemoryError) as error:
        return f"<{error}>"


class CrankPrinter:
    """What print, info locals and a backtrace show for a type of Crank."""

    def __init__(self, ty, value, types):
        self.ty, self.value, self.types = ty, value, types

    def to_string(self):
        return render(self.ty, self.value, self.types)


class CrankPrinters(gdb.printing.PrettyPrinter):
    def __init__(self):
        super().__init__("crank")

    def __call__(self, value):
        ty = value.type
        if ty.strip_typedefs().code == gdb.TYPE_CODE_PTR:
            # A ref or mut parameter is a pointer to the caller's value.
            ty = ty.strip_typedefs().target()
            if ty.strip_typedefs().code != gdb.TYPE_CODE_STRUCT or not int(value):
                return None
            value = value.dereference()
        name = ty.unqualified().name
        if not name or not name.startswith("uni_"):
            return None
        info = quiet_debug_info()
        key = info.get("c_types", {}).get(name)
        return CrankPrinter(key, value, info["types"]) if key else None


class ShownBinding:
    """The interface that GDB reads from a frame decorator."""

    def __init__(self, name, value):
        self.name, self.held = name, value

    def symbol(self):
        return self.name

    def value(self):
        return self.held


class CrankFrame(FrameDecorator):
    """A frame under the name of its Crank function, with the bindings that have run."""

    def __init__(self, base, function):
        super().__init__(base)
        self.crank = function

    def function(self):
        return self.crank["name"]

    def bindings(self, parameter):
        for binding, value in shown_bindings(self.inferior_frame(), self.crank, parameter):
            if value is None:
                value = "<optimized out>"
            elif binding["type"] in ("u8", "i8", "bool"):
                value = int(value)  # not a character
            yield ShownBinding(binding["name"], value)

    def frame_args(self):
        return list(self.bindings(True))

    def frame_locals(self):
        return list(self.bindings(False))


class CrankFrames:
    """Applied by backtrace and by the editors that ask GDB for frames."""

    def __init__(self):
        self.name, self.priority, self.enabled = "crank", 100, True
        gdb.frame_filters[self.name] = self

    def filter(self, frames):
        functions = quiet_debug_info()["functions"]
        for frame in frames:
            function = functions.get(frame.inferior_frame().name())
            yield CrankFrame(frame, function) if function else frame


class CrankCommand(gdb.Command):
    def selected(self):
        info = debug_info()
        frame = gdb.selected_frame()
        function = info["functions"].get(frame.name())
        if not function:
            raise gdb.GdbError("Select a Crank frame from crank-bt")
        return info, frame, function


class CrankBacktrace(gdb.Command):
    """Show Crank frames with their GDB frame numbers and current source lines."""

    def __init__(self):
        super().__init__("crank-bt", gdb.COMMAND_STACK)

    def invoke(self, arg, from_tty):
        functions = debug_info()["functions"]
        frame = gdb.newest_frame()
        while frame:
            function = functions.get(frame.name())
            if function:
                gdb.write(f"#{frame.level()} {function['name']} at "
                          f"{function['file']}:{frame.find_sal().line}\n")
            frame = frame.older()


class CrankLocals(CrankCommand):
    """Show the parameters and the locals that have run in the selected frame."""

    def __init__(self):
        super().__init__("crank-locals", gdb.COMMAND_STACK)

    def invoke(self, arg, from_tty):
        info, frame, function = self.selected()
        for binding, value in itertools.chain(shown_bindings(frame, function, True),
                                              shown_bindings(frame, function, False)):
            gdb.write(f"{binding['name']} = {render(binding['type'], value, info['types'])}\n")


class CrankPrint(CrankCommand):
    """Inspect one Crank expression in the selected frame without running code."""

    def __init__(self):
        super().__init__("crank-print", gdb.COMMAND_DATA)

    def invoke(self, arg, from_tty):
        self.dont_repeat()
        info, frame, function = self.selected()

        def lookup(name):
            return lookup_binding(frame, function, name)

        try:
            gdb.write(inspect_value(arg.strip(), lookup, info["types"]) + "\n")
        except (ValueError, gdb.error) as error:
            raise gdb.GdbError(str(error)) from error


CrankBacktrace()
CrankLocals()
CrankPrint()
CrankFrames()
gdb.printing.register_pretty_printer(None, CrankPrinters(), replace=True)
