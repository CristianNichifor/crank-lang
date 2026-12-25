"""A ModuleStore that also answers for a program with one faulty module.

The answer is what the ordinary check says, so this store gives one only where that follows from its modules:

- The ordinary check reads the modules in the order of the imports and stops at the first fault of the source or
  of a name. When every other module is sound, that is the fault of the faulty one.
- A fault of the checker is found with all others of the program. The other modules have none, as long as they
  see of the faulty module what they saw of it when it was last sound.
- Lowering stops at the first fault too. In the entry, which nobody calls, a fault of the analyses of single functions
  is the first of the program. For another module, and for a rule about calls (key policies, tasks), the order or the
  place follows from the whole program: no answer.

While a module is faulty, its last sound form stands in its place for its importers. Two faulty modules, one that was
never sound or a message that depends on more than one module are for the ordinary check, which WholeProgram asks for.
"""
from dataclasses import dataclass, replace
import re

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import module_owners, trait_module
from crank_lang.frontend.traits import meant_trait
from crank_lang.incremental.module_store import Checked, ModuleStore
from crank_lang.incremental.module_unit import WholeProgram

_NUMBER = re.compile(r"(?<![A-Za-z0-9_])(m|@template_|@constant_)(\d+)(?=_)")


@dataclass
class Refused(Checked):
    """The diagnostics of a faulty program. loaded: whether its modules could be put together, so that it was checked.

    warnings is None when the ordinary check has warnings to show, whose order is not known here."""
    loaded: bool
    read: list  # the files that the ordinary check reads before it stops, in its order

    def fault(self):
        """What the ordinary check raises when it was not loaded."""
        first, *more = self.diagnostics
        fault = Fault(first.code, "", first.token)
        fault.diagnostic, fault.more = first, tuple(more)
        return fault


@dataclass
class _Found:
    path: object
    stage: str  # "parse", "load", "found" or "lower"
    diagnostics: list
    asked: tuple = ()
    warnings: bool = False


class _Answered(Exception):
    """Nothing after this fault matters."""


class FaultStore(ModuleStore):
    ownership = True  # whether the ordinary check lowers a program without [permissions] too: an editor does so on a save

    def check_modules(self):
        self.found, self.pins_differ, self.unparsed = None, False, None
        try: return super().check_modules()
        except _Answered: return self._refuse()

    def check_resident(self):
        found = self.check_modules()
        if not isinstance(found, Refused): self.keep_reached()
        return found

    def finished(self):
        return super().finished() if self.found is None and not self.pins_differ else self._refuse()

    # How a module fails.

    def _parse(self, path):
        try: return super()._parse(path)
        except Fault as fault:
            self.unparsed = path, fault
            raise

    def _read(self, path, loader):
        try: return super()._read(path, loader)
        except Fault as fault:
            if self.unparsed is None or self.unparsed[1] is not fault: raise
            if self.found is not None: raise WholeProgram("two faulty modules") from None
            self.found = _Found(path, "parse", fault.diagnostics)
            if path == self.entry: raise _Answered from None  # it is read before any other
            known = self.modules.get(path)
            if known is None: raise WholeProgram("never sound") from None
            return self._follow(path, known.spellings, loader)  # nobody asks for the imports that it has now

    def check_pins(self):
        try: super().check_pins()
        except Fault: self.pins_differ = True  # a fault that comes before it may still be found

    def _check(self, path):
        if self.found is not None and self.found.path == path: self._stand_in(path, self.modules[path])
        else: super()._check(path)

    def refused(self, module, unit, known, fault):
        path = module.path
        try:
            if self.found is not None: raise WholeProgram("two faulty modules") from None
            if unit.stage == "check": raise WholeProgram("a fault that ends the check") from None
            found = fault.diagnostics
            if unit.stage == "lower":
                if not self.ownership and self.permissions is None: found = []  # nobody looks for it
                elif not self.pins_differ and (path != self.entry or self._about_calls(module)): raise WholeProgram(fault.diagnostic.code) from None
            self.found = _Found(path, unit.stage, found, tuple(unit.asked), bool(module.warnings))
            if path == self.entry: raise _Answered from None
            if known is None: raise WholeProgram("never sound") from None
            if unit.stage != "load":
                module.keep(unit)
                if not known.declares_the_same(module): raise WholeProgram("another interface") from None
        finally:
            if known is not None: self.modules[path] = known  # its source tells that it is not the one of now
        self._stand_in(path, known)

    def _about_calls(self, module):
        """Whether lowering got past the analyses of single functions, or those of tasks may see other modules."""
        return hasattr(module, "brands") or module.tasks or any(self.modules[path].tasks for path in self.done)

    def _stand_in(self, path, known):
        if not self._current_below(known): raise WholeProgram("another module below") from None
        self.modules[path] = known

    # What the ordinary check says then.

    def _discovery(self):
        """The files in the order in which the ordinary check reads them, until it stops, and the imports that it notes."""
        visited, imports, found = {}, [], self.found
        stops = found.path if found is not None and found.stage in {"parse", "load"} else None

        def visit(path):
            visited[path] = len(visited)
            if path == stops:
                for below in found.asked:
                    if below not in visited: visit(below)
                raise _Answered
            spellings, targets = self.targets[path]
            for name, token in spellings:
                if name not in targets: continue
                imports.append((path, name, targets[name], token))
                if targets[name] not in visited: visit(targets[name])
            for below in found.asked if found is not None and path == found.path else self.modules[path].direct:
                if below not in visited: visit(below)
        try: visit(self.entry)
        except _Answered: pass
        finally: visit = None
        return visited, imports

    def _refuse(self):
        visited, imports = self._discovery()
        found, loaded, warnings = self.found, False, []
        if found is None or found.stage in {"found", "lower"}:
            if self.permissions is not None and module_owners(self.entry, imports, self.named)[1]: raise WholeProgram("permissions")
            if self.pins_differ:
                self.imports = imports  # of two files that differ, the first import counts
                try: ModuleStore.check_pins(self)
                except Fault as fault: diagnostics = fault.diagnostics
                else: raise WholeProgram("pins")
            else:
                loaded, diagnostics = True, [self._told(diagnostic, visited) for diagnostic in found.diagnostics]
                if found.warnings or any(self.modules[path].warnings for path in visited if path != found.path): warnings = None
        elif found.stage == "parse": diagnostics = found.diagnostics
        else: diagnostics = [self._told(diagnostic, visited) for diagnostic in found.diagnostics]
        return Refused(diagnostics, warnings, self.rechecked, None, loaded, list(visited))

    def _meant_elsewhere(self):
        """Whether a module that the faulty one does not reach declares a trait that a loop or == can mean."""
        if self.found.path == self.entry: return False
        near = {self.found.path, *self.modules[self.found.path].reach}
        return any(meant_trait(trait) and trait_module(methods) is None for path, module in self.modules.items() if path not in near
                   for trait, methods in module.tables["trait_table"].items())

    def _told(self, diagnostic, visited):
        """A diagnostic of the faulty module with the names that the whole program has."""
        path = str(self.found.path)
        if diagnostic.token.file != path: raise WholeProgram("a fault in another module")
        # The names of all functions are candidates for the hint; a unit has only those that it can reach.
        if diagnostic.code == "E101" and diagnostic.message.startswith("Unknown function ") and not diagnostic.message.endswith(" in this module"):
            raise WholeProgram("a hint from all functions")
        # A loop or == that finds no trait here finds one that a module beside or above this one declares.
        if diagnostic.code in {"E103", "E223", "E391"} and self._meant_elsewhere(): raise WholeProgram("a trait in another module")
        # A note at the import that is shadowed needs the tree of the other module.
        if diagnostic.code in {"E205", "E293"} and not diagnostic.notes: raise WholeProgram("a note in another module")

        def told(text):
            names = {match.group() for match in _NUMBER.finditer(text)}
            if not names: return text
            if len(names) > 1: raise WholeProgram("an order of names")  # they may be sorted by their numbers
            return _NUMBER.sub(lambda match: f"{match[1]}{visited[self.files[int(match[2])]]}", text)
        return replace(diagnostic, message=told(diagnostic.message), hint=told(diagnostic.hint),
                       notes=tuple((told(text), token) for text, token in diagnostic.notes))
