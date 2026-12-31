"""Modules with a file per target: os.native.crk and os.wasm.crk serve import os.{...}.

The targets are the words of crank build --target; --wasi builds are for wasm. A module
has either one plain file for every target or files for single targets, never both, and
all its files declare the same interface (SPEC.md, "Files for one target").
"""
from pathlib import Path

from crank_lang.frontend.frontend import Fault, Parser

TARGETS = ("native", "wasm")
# A platform is a place the C of the native target is compiled for by another build
# system (crank build --emit c). --target takes its name; the files read are those of
# the target it belongs to.
PLATFORMS = {"windows-msvc": "native"}
# The core: modules that need more of the host than every platform's runtime has, each
# with the platforms that have it. An unlisted module runs on every native platform.
HOST_MODULE_PLATFORMS = {}


def require_platform_module(module_name, platform, token, through=()):
    """E208 for an import of a module that the runtime of platform does not have.

    through is the modules that led there from token, the import in the program's own
    source, when a bundled module imports module_name."""
    supported = HOST_MODULE_PLATFORMS.get(module_name)
    if platform is None or supported is None or platform in supported: return
    chain = ": " + " imports ".join([*through, module_name]) if through else ""
    raise Fault("E208", f'{module_name} is not available for target {platform}{chain}', token,
                f"Its runtime exists for {', '.join(supported)}. Check without --target {platform}, or leave the module out of this program.")


# crank check --watch puts a function here. It gets each file and folder that an answer depends on,
# before it is read or tested, and also one that does not exist.
ASKED = [None]


def asked(path):
    if ASKED[0] is not None: ASKED[0](path)


def file_target(path):
    """The target in the name of a file, or None for a file of every target."""
    word = Path(path).name.split(".")[1:-1]
    return word[0] if len(word) == 1 and word[0] in TARGETS else None


def module_stem(path):
    """The name that an import spells for a file: os for os.crk and os.wasm.crk."""
    path = Path(path)
    return path.name.split(".")[0] if file_target(path) else path.stem


def target_file(plain, target):
    return plain.with_name(f"{plain.stem}.{target}{plain.suffix}")


def has_module(plain):
    """Whether a module has a file, for every target or for one."""
    if ASKED[0] is not None:
        for file in (plain, *(target_file(plain, name) for name in TARGETS)): asked(file)
    return plain.is_file() or any(target_file(plain, name).is_file() for name in TARGETS)


def select_file(plain, target, token=None, observe=None):
    """The file of target for the module whose plain file is plain.

    plain itself when the module has no files for single targets, also when it does not
    exist: the loader reports that. observe receives each tested file for a single target
    and whether it exists."""
    found = {}
    asked(plain)
    for name in TARGETS:
        candidate = target_file(plain, name)
        asked(candidate)
        exists = candidate.is_file()
        if observe is not None: observe(candidate, exists)
        if exists: found[name] = candidate
    if not found: return plain
    if plain.is_file():
        name, other = next(iter(found.items()))
        raise Fault("E298", f"Two files serve {name} for module {plain.stem}: {plain} and {other.name}", token,
                    f"{plain.name} is for every target: rename it to the target it is for, or remove {other.name}.")
    if target not in found:
        raise Fault("E297", f"Module {plain.stem} has no file for target {target}: found only {', '.join(path.name for path in found.values())} in {plain.parent}", token,
                    f"Add {target_file(plain, target).name} with the same declarations.")
    return found[target]


def other_files(path):
    """The files of the same module for the other targets, in the order of TARGETS."""
    own = file_target(path)
    if own is None: return []
    plain = path.with_name(module_stem(path) + path.suffix)
    if ASKED[0] is not None:
        for name in TARGETS: asked(target_file(plain, name))
    return [file for name in TARGETS if name != own and (file := target_file(plain, name)).is_file()]


# These modules require host adapters that depend on the target and build options.
TARGET_RESTRICTED_MODULES = {"process": "core:process", "net": "core:net", "server": "core:server"}  # file stem: import spelling


WASI_SOCKET_MODES = {True: (0, "--wasi-socket"), "requests": (1, "--wasi-requests"), "batch": (2, "--wasi-batch"),
                     "grants": (3, "--wasi-grants")}


def require_wasi_socket(wasi_socket, *, wasi, target="wasm", profile="hosted", component=False):
    """Validate the selected Preview 1 socket descriptor and claim mode."""
    if type(wasi_socket) is not bool and (type(wasi_socket) is not str or wasi_socket not in WASI_SOCKET_MODES):
        raise ValueError("E214 expected a boolean WASI socket grant, 'requests', 'batch' or 'grants'")
    if wasi_socket and (not wasi or target != "wasm" or profile != "hosted" or component):
        _, flag = WASI_SOCKET_MODES[wasi_socket]
        raise ValueError(f"E214 {flag} requires --wasi --target wasm and a hosted core module")


def require_target_modules(checker, target, *, wasi=False, wasi_socket=False, profile="hosted", component=False):
    """Report E209 at the import when this target lacks the required host adapter."""
    require_wasi_socket(wasi_socket, wasi=wasi, target=target, profile=profile, component=component)
    if target == "native": return
    for module_name, token in (getattr(checker, "target_restricted_imports", None) or {}).items():
        if module_name == "core:net":
            if wasi and not wasi_socket:
                host = "WASI"
            elif profile == "freestanding":
                host = "freestanding Wasm"
            elif component:
                host = "Wasm components"
            else:
                continue
            raise Fault("E209", f"core:net is not available on {host}: connected streams require a host grant", token,
                        "Use --wasi-socket for a preconnected stream, --wasi-requests for one guest request, --wasi-batch for ordered requests, --wasi-grants for independent streams, a hosted Wasm or native build, or core:net_address for portable numeric addresses.")
        if module_name == "core:server":
            # A hosted module runs and learns NoBackend from server.open.
            if not (wasi or component or profile == "freestanding"): continue
            host = "WASI" if wasi else "Wasm components" if component else "freestanding Wasm"
            raise Fault("E209", f"core:server is not available on {host}", token,
                        "Use --target native on Linux or macOS (experimental) and start the program with crank-stream --listen. On Windows add --experimental-windows-server.")
        raise Fault("E209", f"{module_name} is not available on Wasm: it starts other programs, which Wasm and WASI cannot", token,
                    "Build this program with --target native, or leave the module out of what the Wasm build imports.")


def require_target(checker, target, *, wasi=False, wasi_socket=False, profile="hosted", component=False):
    """Refuse to emit for a target that other files were selected for, or that a module cannot run on."""
    require_target_modules(checker, target, wasi=wasi, wasi_socket=wasi_socket, profile=profile, component=component)
    selected = getattr(checker, "target_files", None)
    if selected is None or selected[0] == target: return
    built, names = selected
    if target == "both":
        raise ValueError(f"{', '.join(names)} has a file for each target, so one build makes one target: add --target native or --target wasm")
    raise ValueError(f"The program was checked with the files for {built} of {', '.join(names)}; check it for {target}")


class _Declarations(Parser):
    """The parser, also recording the tokens of each top-level declaration without its blocks."""
    def __init__(self, source, path):
        super().__init__(source, file=str(path))
        self.depth = self.block_depth = 0
        self.cuts = []
        self.found = []  # (node, its tokens; a block is None)

    def decl(self):
        first, outer, cuts = self.pos, self.depth == 0, self.cuts
        if outer: self.cuts = []
        self.depth += 1
        try: node = super().decl()
        finally: self.depth -= 1
        if outer:
            tokens, at = [], first
            for start, end in self.cuts:
                tokens += [*self.tokens[at:start], None]
                at = end
            self.found.append((node, tokens + self.tokens[at:self.pos]))
            self.cuts = cuts
        return node

    def block(self):
        first = self.pos
        self.block_depth += 1
        try: return super().block()
        finally:
            self.block_depth -= 1
            if not self.block_depth: self.cuts.append((first, self.pos))


def interface(path, source, named):
    """{declaration: (its token, its words, its text)} of what a file exports.

    It holds each exported declaration, the private ones it names, and the impl and
    keypolicy blocks of these, without the bodies of functions. A name that an import
    binds is replaced by what it stands for, so the files may import differently."""
    from crank_lang.frontend.modules import parse_import
    parser = _Declarations(source, path)
    parser.program()
    if parser.diagnostics:
        d = parser.diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    selected, namespaces, declared, attached = {}, {}, {}, []
    for node, tokens in parser.found:
        if node.kind == "import":
            module, names, namespace = parse_import(node, named)
            selected.update((name, f"{module}.{name}") for name in names)
            if namespace is not None: namespaces[namespace] = module
        elif tokens[0].text in {"impl", "keypolicy"}: attached.append((node, tokens))
        elif node.kind not in {"module", "test"}: declared[node.value] = node, tokens

    def words(tokens):
        """The words of a declaration, and the local declarations that it names."""
        spelled, local = [], []
        for at, token in enumerate(tokens):
            if token is None: spelled.append("{}"); continue
            text = token.text
            before = tokens[at - 1] if at else None
            after = tokens[at + 1] if at + 1 < len(tokens) else None
            if token.kind == "id" and not (before is not None and before.text == ".") and not (after is not None and after.text == ":"):
                if after is not None and after.text == "." and text in namespaces: text = namespaces[text]
                elif text in selected: text = selected[text]
                elif text in declared: local.append(text)
            if text not in {",", ";"}: spelled.append(text)  # separators that a layout may leave out
        return tuple(spelled), local

    found, pending = {}, [name for name, (node, _) in declared.items() if node.attrs.get("export") or node.attrs.get("c_export")]
    blocks = [(node, tokens, *words(tokens)) for node, tokens in attached]
    while pending:
        name = pending.pop()
        if name in found: continue
        node, tokens = declared[name]
        spelled, local = words(tokens)
        found[name] = tokens[0], spelled, _text(tokens)
        pending += local
        for _, tokens, spelled, local in blocks:
            if name in local:
                found[" ".join(_head(spelled))] = tokens[0], spelled, _text(tokens)
                pending += local
    return found


def _head(spelled):
    """impl Show for Box of an impl block; the words before its first brace."""
    for at, word in enumerate(spelled):
        if word in {"{", "{}", "="}: return spelled[:at]
    return spelled


def _text(tokens):
    words, end = [], None
    for token in tokens:
        if token is None: words.append(" { ... }"); end = None; continue
        if end is not None and token.start != end: words.append(" ")
        words.append(token.text)
        end = token.end
    text = "".join(words)
    return text if len(text) <= 160 else text[:157] + "..."


def compare_interfaces(path, source, other, other_source, named):
    """E299 at the first declaration that two files of one module do not share."""
    mine, theirs = interface(path, source, named), interface(other, other_source, named)
    name, other_name = Path(path).name, Path(other).name
    hint = "The files of one module declare the same interface. Only bodies and unexported declarations may differ."
    for declaration, (token, spelled, text) in mine.items():
        if declaration not in theirs:
            raise Fault("E299", f"{name} declares {declaration}, but {other_name} does not", token, hint)
        if theirs[declaration][1] != spelled:
            raise Fault("E299", f"{name} and {other_name} declare {declaration} differently: {text} and {theirs[declaration][2]}", token, hint)
    for declaration, (token, _, _) in theirs.items():
        if declaration not in mine:
            raise Fault("E299", f"{other_name} declares {declaration}, but {name} does not", token, hint)
