"""Language server over stdio (slice 1): diagnostics and definition.

Run: python3 uni.py lsp

Each request re-resolves and re-checks the document as an entry module with
the real ModuleLoader and Checker. Open buffers overlay the files on disk, and
one process-local ParseCache reuses parse trees of modules whose text did not
change, so an edit re-parses only the edited module.

SemanticSession is not used here: it stores only successful lowered IR and
reports only the first diagnostic, while an editor needs every checker
diagnostic and no lowering.

Positions are 0-based lines and code point columns; clients that negotiate
UTF-16 see shifted columns only on lines with astral characters.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlparse
from urllib.request import pathname2url

from frontend import Fault
from modules import ModuleLoader, ParseCache

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_RENAMED = re.compile(r"(?:m\d+__|@template_\d+_)(.*)")
_DECLARATION_KINDS = frozenset({"fn", "type", "enum", "context", "foreign_allocator"})


def path_from_uri(uri):
    return str(Path(unquote(urlparse(uri).path)).resolve())


def uri_from_path(path):
    return "file://" + pathname2url(str(path))


class OverlayLoader(ModuleLoader):
    def __init__(self, overlay, parse_cache):
        super().__init__(parse_cache=parse_cache)
        self.overlay = overlay

    def read_source(self, path):
        text = self.overlay.get(str(path))
        return path.read_text() if text is None else text


def _diagnostic(diagnostic):
    token = diagnostic.token
    line = max(token.line - 1, 0)
    column = max(token.col - 1, 0)
    width = max(len(token.text), 1)
    message = diagnostic.message + (f"\nhelp: {diagnostic.hint}" if diagnostic.hint else "")
    return {"range": {"start": {"line": line, "character": column},
                      "end": {"line": line, "character": column + width}},
            "severity": 1, "code": diagnostic.code, "source": "crank", "message": message}


class Server:
    def __init__(self, output):
        self.output = output
        self.documents = {}          # resolved path -> buffer text
        self.parse_cache = ParseCache()
        self.published = {}          # entry path -> paths it last published to
        self.declarations = {}       # entry path -> [(name, path, line, column)]
        self.shutdown_requested = False

    def send(self, message):
        data = json.dumps(message, separators=(",", ":")).encode("utf-8")
        self.output.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
        self.output.flush()

    def analyse(self, path):
        """Check one entry module; return {path: [diagnostics]}."""
        loader = OverlayLoader(self.documents, self.parse_cache)
        found = []
        try:
            program = loader.discover(path)
            self.declarations[path] = self._index(loader, program)
            _, found = loader.check(program)
        except Fault as fault:
            found = [fault.diagnostic]
        except RecursionError:
            found = []
        grouped = {path: []}
        for diagnostic in found:
            target = str(Path(diagnostic.token.file).resolve()) if diagnostic.token.file else path
            grouped.setdefault(target, []).append(_diagnostic(diagnostic))
        return grouped

    def _index(self, loader, program):
        entries = []
        for node in program.children:
            if node.kind not in _DECLARATION_KINDS or not node.token.file:
                continue
            match = _RENAMED.fullmatch(node.value)
            name = match.group(1) if match else node.value
            file = str(Path(node.token.file).resolve())
            source = loader.sources.get(file, "")
            found = re.compile(r"\b" + re.escape(name) + r"\b").search(source, node.token.end)
            offset = found.start() if found else node.token.start
            line = source.count("\n", 0, offset)
            column = offset - (source.rfind("\n", 0, offset) + 1)
            entries.append((name, file, line, column, len(name)))
        return entries

    def publish(self, path):
        grouped = self.analyse(path)
        for stale in self.published.get(path, set()) - set(grouped):
            grouped[stale] = []
        self.published[path] = {p for p, items in grouped.items() if items} | {path}
        for target, items in grouped.items():
            self.send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                       "params": {"uri": uri_from_path(target), "diagnostics": items}})

    def text_of(self, path):
        text = self.documents.get(path)
        return Path(path).read_text() if text is None else text

    def definition(self, params):
        path = path_from_uri(params["textDocument"]["uri"])
        position = params["position"]
        lines = self.text_of(path).split("\n")
        if position["line"] >= len(lines):
            return None
        text = lines[position["line"]]
        word = next((m.group() for m in _WORD.finditer(text)
                     if m.start() <= position["character"] <= m.end()), None)
        if word is None:
            return None
        if path not in self.declarations:
            self.analyse(path)
        candidates = [d for d in self.declarations.get(path, ()) if d[0] == word]
        candidates.sort(key=lambda d: d[1] != path)
        return [{"uri": uri_from_path(file),
                 "range": {"start": {"line": line, "character": column},
                           "end": {"line": line, "character": column + width}}}
                for _, file, line, column, width in candidates[:1]] or None

    def handle(self, message):
        method = message.get("method")
        params = message.get("params") or {}
        if method == "initialize":
            return {"capabilities": {
                "textDocumentSync": {"openClose": True, "change": 1, "save": {"includeText": False}},
                "definitionProvider": True},
                "serverInfo": {"name": "crank-lsp", "version": "0.1"}}
        if method == "shutdown":
            self.shutdown_requested = True
            return None
        if method == "textDocument/definition":
            return self.definition(params)
        if method in {"textDocument/didOpen", "textDocument/didChange",
                      "textDocument/didSave", "textDocument/didClose"}:
            document = params["textDocument"]
            path = path_from_uri(document["uri"])
            if method == "textDocument/didOpen":
                self.documents[path] = document["text"]
            elif method == "textDocument/didChange":
                # Full synchronisation only: the last change holds the whole text.
                self.documents[path] = params["contentChanges"][-1]["text"]
            elif method == "textDocument/didClose":
                self.documents.pop(path, None)
                self.declarations.pop(path, None)
                for target in self.published.pop(path, ()):
                    self.send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                               "params": {"uri": uri_from_path(target), "diagnostics": []}})
                return None
            self.declarations.pop(path, None)
            self.publish(path)
        return None


def read_message(stream):
    length = None
    while True:
        line = stream.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        name, _, value = line.decode("ascii").partition(":")
        if name.lower() == "content-length":
            length = int(value)
    if length is None:
        raise ValueError("LSP message without Content-Length")
    return json.loads(stream.read(length).decode("utf-8"))


def serve(input_stream=None, output_stream=None):
    input_stream = input_stream or sys.stdin.buffer
    server = Server(output_stream or sys.stdout.buffer)
    while True:
        message = read_message(input_stream)
        if message is None:
            return 1
        if message.get("method") == "exit":
            return 0 if server.shutdown_requested else 1
        try:
            result = server.handle(message)
        except Exception as error:   # A failed request must not end the session.
            if "id" in message:
                server.send({"jsonrpc": "2.0", "id": message["id"],
                             "error": {"code": -32603, "message": f"{type(error).__name__}: {error}"}})
            continue
        if "id" in message:
            server.send({"jsonrpc": "2.0", "id": message["id"], "result": result})


if __name__ == "__main__":
    raise SystemExit(serve())
