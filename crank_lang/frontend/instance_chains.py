"""The order in which copies of generic functions ask for each other, and the error for a chain without end.

A program may have any number of copies. A function whose copies ask for ever
larger types would never be done, so the type arguments of a copy nest at most
TYPE_LEVELS levels. Integer arguments need no limit: the checker refuses a call
whose integers it cannot prove to stay in their range (E181, E182).
"""
from dataclasses import dataclass
from types import MethodType
from weakref import WeakMethod, ref

TYPE_LEVELS = 64


@dataclass(slots=True)
class Link:
    template: str
    arguments: tuple
    levels: int  # nesting of the deepest type argument
    parent: str  # the copy or function that asked for this one
    grows: bool  # part of a chain in which a function asks for itself with deeper types


def asking(checker):
    """The function or test that the checker is in, as the parent of the copies it asks for."""
    return f'the test "{checker.current.value}"' if checker.current.kind == "test" else checker.current.value


def release_owner(checker):
    """Let the chains of a checker that has finished refer to it weakly.

    The callback the checker gave them closes over it, so the two hold each other
    and the whole checked program. Names are still spelled the same way afterwards."""
    from crank_lang.frontend.closures import display
    chains = getattr(checker, "chains", None)  # absent when elaboration failed
    if chains is not None:
        owner = ref(checker)
        chains.spell = lambda name: display(owner(), name)


class InstanceChains:
    def __init__(self, data, spell):
        self.data = data
        # The owner of these chains gives its own method. It outlives them, and a strong
        # reference back would keep its whole program until a full collection.
        if isinstance(spell, MethodType):
            method = WeakMethod(spell)
            def spell(name):
                owned = method()
                return name if owned is None else owned(name)  # as the chains of a freed checker
        self.spell = spell  # the name of a function as its source has it
        self.links = {}

    def record(self, key, template, arguments, parent, site, *, closures=False):
        """Note that parent asks for the copy key of template. True if it is part of a growing chain.

        Such a copy must be worked on before any other: a function that asks for
        itself twice has 2**64 copies of at most 64 levels, and one path through them
        reaches the limit at once.
        """
        levels = max((self.data.nesting(value) for value in arguments if type(value) is not int), default=0)
        above = self.links.get(parent)
        same = [link for link in self._ancestors(parent) if link.template == template] if above and (levels or closures) else ()
        grows = bool(above) and (above.grows or any(link.levels < levels for link in same))
        self.links[key] = Link(template, arguments, levels, parent, grows or closures and len(same) > 1)
        if levels > TYPE_LEVELS:
            raise self.fault(key, site, f"whose types nest more than {TYPE_LEVELS} levels")
        if closures and len(same) > TYPE_LEVELS:
            raise self.fault(key, site, f"that is longer than {TYPE_LEVELS}",
                             "Each copy passes a new closure to the next one. Pass on the closure that the function was given.")
        return self.links[key].grows

    def record_checked(self, checker, key, template, arguments, site, added=1, *, closures=False):
        """record for a copy that the checker made: the last added declarations of the program.

        The checker takes the declarations in their order, so those of a growing chain go next."""
        from crank_lang.frontend.frontend import Fault
        declarations = checker.program.children
        here = lambda: next(i for i, node in enumerate(declarations) if node is checker.current) + 1
        try: grows = self.record(key, template, arguments, asking(checker), site, closures=closures)
        except Fault:
            # The checker goes on after an error, but not with the other copies.
            place = here()
            declarations[place:] = [node for node in declarations[place:] if node.kind != "fn" or node.value not in self.links]
            raise
        if grows:
            place = here()
            declarations[place:place] = declarations[-added:]
            del declarations[-added:]

    def _ancestors(self, key):
        while (link := self.links.get(key)) is not None:
            yield link
            key = link.parent

    def fault(self, key, site, limit, hint="Each copy asks for the next one with a larger type. Call the function with the type it already has."):
        """E183 with the first copies of the chain that ends in key and the function that starts it."""
        from crank_lang.frontend.frontend import Fault
        path = [*self._ancestors(key)][::-1]
        template = path[-1].template
        first = next(i for i, link in enumerate(path) if link.template == template)
        if first == len(path) - 1:
            return Fault("E183", f"A type argument of {self.spell(template)} nests {path[-1].levels} levels; the limit is {TYPE_LEVELS}", site)
        chain = {link.template for link in path[first:]}
        while first and path[first - 1].template in chain: first -= 1
        start = path[first].parent if not first else path[first - 1].template
        shown = [self.spell(link.template) + (f"({', '.join(map(str, link.arguments))})" if link.arguments else "")
                 for link in path[first:first + 4]]
        return Fault("E183", self.data.readable(
            f"{self.spell(start)} starts a chain of copies of {self.spell(path[first].template)} {limit}: "
            f"{' -> '.join([self.spell(start), *shown])} -> ..."), site, hint)
