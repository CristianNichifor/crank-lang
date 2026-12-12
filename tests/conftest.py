"""pytest loads this before the tests. Other entry points start them through conformance.command."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.checks.conformance import no_core_dump

no_core_dump()
