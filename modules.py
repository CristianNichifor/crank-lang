"""Deterministic local modules with selective imports and private declarations.

`import math.{sum}` loads math.uni relative to the importing file. Only `export`
declarations are importable; private helpers receive a module-qualified identity.
"""
from pathlib import Path
import copy
import re
from frontend import Parser, Checker, Node, Ty, Fault, Diagnostic

class ModuleLoader:
    def __init__(self):
        self.modules = {}
        self.active = []
        self.units = []
        self.sources = {}
    def error(self, code, message, token, hint=""):
        raise Fault(code, message, token, hint)
    def visit(self, path, entry=False, import_token=None):
        path = Path(path).resolve()
        if len(self.active)>128: self.error("E201","Import nesting exceeds 128 modules",import_token)
        if path in self.active: self.error("E201", "Import cycle: " + " -> ".join(p.name for p in [*self.active, path]), import_token)
        if path in self.modules: return self.modules[path]
        if not path.is_file(): self.error("E202", f"Module file not found: {path}", import_token)
        source = path.read_text()
        self.sources[str(path)] = source
        parser = Parser(source)
        for token in parser.lossless: token.file = str(path)
        try: program = parser.program()
        except RecursionError: self.error("E003","Source nesting exceeds the frontend limit",parser.t)
        if parser.diagnostics:
            d = parser.diagnostics[0]; raise Fault(d.code,d.message,d.token,d.hint)
        index = len(self.modules)
        decls = {n.value:n for n in program.children if n.kind in {"fn","type","context","enum"}}
        renamed = {name:name if entry else f"m{index}__{name}" for name in decls}
        public = {name:renamed[name] for name,n in decls.items() if n.attrs.get("export")}
        self.modules[path] = public
        self.active.append(path)
        imported = {}
        for n in program.children:
            if n.kind != "import": continue
            match = re.fullmatch(r"([A-Za-z_][\w.]*)\.\{([A-Za-z_][\w,]*)\};?", n.value)
            if not match: self.error("E203", "Use selective imports: import math.{sum,average}", n.token)
            module_name, names = match.groups()
            target = path.parent.joinpath(*module_name.split('.')).with_suffix('.uni')
            if not target.is_file() and module_name.startswith("core."):
                target = Path(__file__).parent.joinpath(*module_name.split('.')).with_suffix('.uni')
            symbols = self.visit(target, import_token=n.token)
            for name in names.split(','):
                if name not in symbols: self.error("E204", f"{name} is not exported by {module_name}", n.token)
                if name in imported or name in renamed: self.error("E104", f"Import conflicts with declaration {name}", n.token)
                imported[name] = symbols[name]
        mapping = {**imported, **renamed}
        def ty(t):
            if not isinstance(t,Ty): return t
            return Ty(mapping.get(t.name,t.name),ty(t.elem),t.size)
        def rewrite(n):
            if n.kind in {"fn","type","context","enum","record"}: n.value=mapping.get(n.value,n.value)
            if n.kind == "name": n.value=mapping.get(n.value,n.value)
            if n.kind == "arm": n.attrs["enum"] = mapping.get(n.attrs["enum"],n.attrs["enum"])
            if n.kind == "call" and n.children[0].kind == "member" and not (n.children[0].children[0].kind == "name" and n.children[0].children[0].value in mapping):
                n.children[0].value=mapping.get(n.children[0].value,n.children[0].value)
            if n.kind == "with": n.value=mapping.get(n.value,n.value)
            for key in ("type","resolved","return"):
                if key in n.attrs: n.attrs[key]=ty(n.attrs[key])
            if n.attrs.get("using"): n.attrs["using"]=mapping.get(n.attrs["using"],n.attrs["using"])
            for c in n.children: rewrite(c)
            for key in ("params","body","else","arms"):
                for c in n.attrs.get(key,[]): rewrite(c)
            for c in n.attrs.get("fields",{}).values(): rewrite(c)
        # Import names are not runtime namespace objects. A local binding may not
        # shadow a module declaration/import; this keeps resolution unambiguous.
        for n in program.children:
            def verify_local(node):
                if node.kind in {"bind","param","for"} and node.value in mapping:
                    self.error("E205", f"Local name {node.value} shadows a module symbol", node.token)
                if node.kind == "arm" and node.attrs["payload_name"] in mapping:
                    self.error("E205", "Pattern binding shadows a module symbol",node.token)
                for c in node.children: verify_local(c)
                for key in ("params","body","else","arms"):
                    for c in node.attrs.get(key,[]): verify_local(c)
            if n.kind in {"fn","test"}: verify_local(n)
            original = n.value
            rewrite(n)
            if n.kind in {"fn","type","context","enum"}:
                if entry and n.attrs.get("export"): n.attrs["public_name"]=original
                if not entry: n.attrs["export"]=False
            if n.kind not in {"module","import"}: self.units.append(n)
        self.active.pop()
        return public
    def load(self, path):
        self.visit(path,entry=True)
        token = self.units[0].token if self.units else Parser("").t
        program=Node("program",token,children=self.units)
        checker=Checker(program)
        diagnostics=checker.check()
        return program,checker,diagnostics,self.sources

def compile_path(path):
    return ModuleLoader().load(path)
