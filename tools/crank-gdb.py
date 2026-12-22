"""Source in GDB with a native debug executable and its module.ir.json."""

import json
from pathlib import Path
import sys

import gdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from crank_lang.debug_inspect import inspect_value
finally:
    sys.path.pop(0)


def debug_info():
    program = gdb.current_progspace().filename
    if not program:
        raise gdb.GdbError("Load a Crank native executable first")
    path = Path(program).with_name("module.ir.json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))["c_debug"]
    except (OSError, ValueError, KeyError) as error:
        raise gdb.GdbError(f"Expected Crank debug information in {path}") from error


def lookup_binding(frame, function, source_name):
    # Clang can expose stack slots before their initializing statement runs.
    # Require both a preceding declaration and a visible lexical block.
    line = frame.find_sal().line
    for binding in reversed(function["bindings"]):
        if binding["name"] != source_name:
            continue
        if not binding["parameter"] and binding["line"] >= line:
            continue
        name = binding["c_name"]
        if not name:
            return binding["type"], None
        try:
            value = frame.read_var(name)
        except ValueError:
            continue  # outside this block
        if value.is_optimized_out:
            value = None
        elif binding["indirect"]:
            value = value.dereference()
        return binding["type"], value
    raise ValueError(f"No visible Crank binding named {source_name}")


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


class CrankPrint(gdb.Command):
    """Inspect one Crank expression in the selected frame without running code."""

    def __init__(self):
        super().__init__("crank-print", gdb.COMMAND_DATA)

    def invoke(self, arg, from_tty):
        self.dont_repeat()
        info = debug_info()
        frame = gdb.selected_frame()
        function = info["functions"].get(frame.name())
        if not function:
            raise gdb.GdbError("Select a Crank frame from crank-bt")

        def lookup(name):
            return lookup_binding(frame, function, name)

        try:
            gdb.write(inspect_value(arg.strip(), lookup, info["types"]) + "\n")
        except (ValueError, gdb.error) as error:
            raise gdb.GdbError(str(error)) from error


CrankBacktrace()
CrankPrint()
