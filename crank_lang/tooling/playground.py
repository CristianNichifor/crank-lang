"""Small loopback-only editor. Interprets the toy language, never Python source."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import json
import io
import base64
import tempfile
import subprocess
from crank_lang.frontend.frontend import compile_source, Fault
from crank_lang.backends.c.backend import build
from crank_lang.tooling.run_folders import build_path
from urllib.parse import urlparse
from crank import ROOT, evaluate

class Handler(BaseHTTPRequestHandler):
    def respond(self, status, data, content_type="application/json"):
        if isinstance(data, (dict, list)): data = json.dumps(data).encode()
        elif isinstance(data, str): data = data.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/": return self.respond(200, (ROOT / "crank_lang/tooling/playground.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/favicon.ico": return self.respond(204, b"", "image/x-icon")
        if path in {"/wasm-runtime.mjs","/wasm-worker.mjs"}:
            return self.respond(200,(ROOT/"runtime"/"js"/path[1:]).read_bytes(),"text/javascript; charset=utf-8")
        if path == "/examples":
            return self.respond(200, {str(p.relative_to(ROOT / "examples")): p.read_text() for p in sorted((ROOT / "examples").rglob("*.crk"))})
        if path in {"/module.wasm", "/module.json"}:
            p = build_path(ROOT / "examples" / "numeric.crk") / path[1:]
            if p.exists(): return self.respond(200, p.read_bytes(), "application/wasm" if p.suffix == ".wasm" else "application/json")
        return self.respond(404, {"error": "Not found"})
    def do_POST(self):
        if self.path not in {"/evaluate","/compile"}: return self.respond(404, {"error": "Not found"})
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"}:
            return self.respond(403, {"error": "Cross-origin requests are disabled"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536: return self.respond(413, {"error": "Source request must be at most 64 KiB"})
            data = json.loads(self.rfile.read(length))
            source, action = data.get("source"), data.get("action", "run")
            if not isinstance(source, str) or action not in {"run", "check", "test", "ast"}: raise ValueError("Invalid source or action")
            if self.path == "/compile":
                backend = data.get("backend", "clang")
                if backend not in {"clang", "direct"}: raise ValueError("Invalid Wasm backend")
                ast,parser,checker,diagnostics=compile_source(source)
                if diagnostics:
                    return self.respond(200,{"ok":False,"diagnostics":[d.render(source,"editor.crk") for d in diagnostics]})
                directory=ROOT/"outputs"/"playground"
                directory.mkdir(parents=True,exist_ok=True)
                with tempfile.TemporaryDirectory(prefix="build-",dir=directory) as tmp:
                    if backend == "direct":
                        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
                        artifacts,manifest=build_direct(checker,tmp,wasm_simd=False)
                    else:
                        artifacts,manifest=build(checker,tmp,target="wasm")
                    wasm=(Path(tmp)/"module.wasm").read_bytes()
                return self.respond(200,{"ok":True,"backend":backend,"manifest":manifest,"wasm":base64.b64encode(wasm).decode(),"bytes":len(wasm)})
            input_text = data.get("input", "")
            if not isinstance(input_text, str): raise ValueError("Input must be UTF-8 text")
            input_stream = io.BytesIO(input_text.encode("utf-8"))
            result = evaluate(source, action, input_reader=input_stream.read)
            return self.respond(200, result)
        except Fault as e: return self.respond(200,{"ok":False,"diagnostics":[d.render(source,"editor.crk") for d in e.diagnostics]})
        except subprocess.CalledProcessError as e: return self.respond(500,{"error":e.stderr})
        except subprocess.TimeoutExpired: return self.respond(500,{"error":"Compilation timed out"})
        except (ValueError, RecursionError) as e: return self.respond(400, {"error": str(e)})
    def log_message(self, fmt, *args): pass

def serve(port=8765):
    server = HTTPServer(("127.0.0.1", port), Handler)
    print(f"Prototype playground: http://127.0.0.1:{server.server_port}", flush=True)
    print("Interpreter and editor-to-Wasm compiler. Ctrl+C stops the server.", flush=True)
    try: server.serve_forever()
    finally: server.server_close()
