"""Debug one local hosted Crank Wasm build, without evaluating guest code."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from crank_lang.debug_inspect import inspect_value
from .dwarf import Debug


def breakpoint_offsets(locations, spec):
    path, _, line = spec.rpartition(":")
    if not path or not line.isdecimal():
        raise ValueError(f"expected FILE:LINE, got {spec}")
    files = {f for f, _ in locations.values() if f == path or Path(f).name == path}
    if len(files) > 1:
        raise ValueError(f"ambiguous breakpoint {spec}, use a full path")
    offsets = {pc for pc, (f, n) in locations.items() if f in files and n == int(line)}
    if not offsets:
        raise ValueError(f"no statement for {spec}")
    return offsets


def command(frames, read):
    current = 0
    print("#0", frames[0].label, file=sys.stderr)
    while True:
        if sys.stdin.isatty():
            print("wasm> ", file=sys.stderr, end="", flush=True)
        text = sys.stdin.readline()
        if not text:
            return "quit"
        verb, _, arg = text.strip().partition(" ")
        frame = frames[current]
        try:
            if verb in ("continue", "step", "next", "quit") and not arg:
                return verb
            if verb == "bt":
                for i, item in enumerate(frames):
                    print(f"#{i}", item.label, file=sys.stderr)
            elif verb == "frame" and arg.isdecimal() and int(arg) < len(frames):
                current = int(arg)
                print(f"#{current}", frames[current].label, file=sys.stderr)
            elif verb in ("locals", "print"):
                for expr in frame.variables if verb == "locals" else [arg]:
                    value = inspect_value(expr, lambda key: frame.lookup(key, read), frame.debug.types)
                    print(expr, value, file=sys.stderr)
            else:
                print("bt | frame N | locals | print PATH | step | next | continue | quit", file=sys.stderr)
        except ValueError as exc:
            print(exc, file=sys.stderr)


def run(directory, specs):
    module = directory / "module.wasm"
    entry = json.loads((directory / "module.json").read_text())["__run"]["symbol"]
    debug = Debug(module, json.loads((directory / "module.ir.json").read_text()))
    stops = set()
    for spec in specs:
        stops.update(breakpoint_offsets(debug.locations, spec))
    script = Path(__file__).with_name("session.mjs")
    with subprocess.Popen(["node", script, module], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8") as node:
        def send(**request):
            print(json.dumps(request), file=node.stdin, flush=True)

        def receive():
            data = node.stdout.readline()
            if not data:
                raise ValueError("inspector disconnected")
            message = json.loads(data)
            if "error" in message:
                raise ValueError(message["error"])
            return message

        def read(**request):
            send(**request)
            return receive()["value"]

        try:
            send(offsets=list(debug.locations), entry=entry)
            mode, depth = "continue" if specs else "step", 0
            while True:
                event = receive()
                if "exit" in event:
                    return event["exit"]
                if "output" in event:
                    print(event["output"], end="", flush=True)
                    continue
                pcs = event["pcs"]
                row = debug.row(pcs[0])
                if row in stops or mode != "continue":
                    frames = list(debug.frames(pcs))
                    if frames and (row in stops or mode == "step" or len(frames) <= depth):
                        mode, depth = command(frames, read), len(frames)
                        if mode == "quit":
                            return 0
                send(resume=True)
        finally:
            if node.poll() is None:
                node.kill()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("-b", "--breakpoint", action="append", default=[], metavar="FILE:LINE")
    args = parser.parse_args()
    try:
        sys.exit(run(args.directory, args.breakpoint))
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Wasm debugger failed: {error}")
