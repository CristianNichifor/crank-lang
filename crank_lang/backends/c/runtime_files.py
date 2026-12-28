"""Read the C runtime selected by this emission, including separately linked helpers."""
from contextvars import ContextVar
from pathlib import Path

ROOT = Path(__file__).parents[3] / "runtime/c"
# Build watch records the bytes consumed by the emitter. Other builds use
# the ordinary reader, including builds that maintain their own receipts.
reader = ContextVar("runtime_reader", default=None)


def read(name):
    path = ROOT / name
    observe = reader.get()
    return path.read_text() if observe is None else observe(path)
