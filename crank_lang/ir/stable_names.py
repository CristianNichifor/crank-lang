"""Names of functions, types and tables that depend on the source alone.

The checker numbers modules (m3__push), generic data (@data_2), closures and
copies in the order it meets them, so one more import renumbers all of them.
Emitted C names come from here instead: the number of a module becomes its path
as imports spell it, and a made name becomes what it was made from. No name
holds a directory of the machine.
"""
from hashlib import sha256
from pathlib import PurePosixPath
import re

_NUMBERED = re.compile(r"@(?:template|constant)_(\d+)_|(?:(?<![A-Za-z0-9_@])|(?<=__))m(\d+)__|@data_\d+")
_WORD = re.compile(r"[\w@]+")
READABLE = 48


def module_names(files, entry, imports):
    """The name of each file: "" for the entry, core:map, geo:shapes/area or lib/util.

    A file of a collection has the collection's name. Any other file is named
    from its importer's folder, so from the entry's folder or the collection's.
    imports holds (importer, module as written, file, token). Every file is a resolved path.
    """
    from crank_lang.frontend.modules import _resolved_builtin_module_name
    from crank_lang.frontend.target_files import module_stem
    names = {entry: ""}
    for file in files:
        shipped = _resolved_builtin_module_name(file)
        if file not in names and shipped: names[file] = shipped.replace(".", ":", 1).replace(".", "/")
    found = {}
    for _, module, file, _ in imports:
        if ":" in module and file not in names: found.setdefault(file, set()).add(module)
    searching = True
    while searching:
        names |= {file: min(spellings) for file, spellings in found.items()}
        found = {}
        for importer, module, file, _ in imports:
            if file in names or importer not in names: continue
            collection, colon, path = names[importer].rpartition(":")
            folder = PurePosixPath(path).parent
            found.setdefault(file, set()).add(collection + colon + str(folder.joinpath(*module.split("."))))
        searching = bool(found)
    # Two files can share a name only through a link to a module's file.
    taken, result = {}, []
    for file in files:
        name = names[file] if file in names else module_stem(file)
        taken[name] = taken.get(name, 0) + 1
        result.append(name if taken[name] == 1 else f"{name}~{taken[name]}")
    return tuple(result)


class StableNames:
    """modules: the names of module_names, by module number. made: what each
    generated name was made from, itself a text with internal names."""
    def __init__(self, modules=(), made=None):
        self.modules, self.made = modules, made or {}
        self._words = {}

    def text(self, text):
        """text with every numbered name replaced by a stable one; different texts stay different."""
        return _WORD.sub(lambda match: self._word(match[0]), text)

    def _word(self, word):
        known = self._words.get(word)
        if known is None:
            origin = self.made.get(word)
            known = self._words[word] = self.text(origin) if origin is not None else _NUMBERED.sub(self._numbered, word)
        return known

    def _numbered(self, match):
        index = match[1] or match[2]
        if index is None: return self._word(match[0]) if match[0] in self.made else match[0]
        if int(index) >= len(self.modules): return match[0]  # an identifier of the source
        module = self.modules[int(index)]
        return f"{module}::" if module else ""

    def symbol(self, prefix, name, identity=None):
        """A C name: prefix, the readable end of name, and a digest of all of it.

        The specialisation of a generic function passes its identity (the function
        and its compile-time arguments), since its own name ends in a number.
        """
        name = self.text(re.sub(r"__ct_\d+_*$", "", name) if identity else name)
        readable = re.sub(r"[^A-Za-z0-9]+", "_", name) if not name.isidentifier() or not name.isascii() else name
        return f"{prefix}{readable[-READABLE:].lstrip('_')}_{self.digest(self.text(identity) if identity else name)}"

    @staticmethod
    def digest(text):
        return sha256(text.encode()).hexdigest()[:12]
