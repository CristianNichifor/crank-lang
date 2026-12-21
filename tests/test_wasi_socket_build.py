"""Preview 1 socket grants require deliberate build and runtime choices."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports
from crank_lang.frontend.target_files import require_target
from tools.checks.conformance import checked


FIXTURES = Path(__file__).parent / "fixtures"


class WasiSocketBuildTests(unittest.TestCase):
    def test_flag_requires_a_hosted_wasi_command(self):
        for target, options in [
            ("native", {}), ("both", {"wasi": True}), ("wasm", {}),
            ("wasm", {"wasi": True, "component": True}),
            ("wasm", {"wasi": True, "profile": "freestanding"}),
        ]:
            with self.subTest(target=target, options=options):
                with self.assertRaisesRegex(ValueError, "E214 --wasi-socket"):
                    require_target(None, target, wasi_socket=True, **options)

    def test_clang_does_not_share_the_filesystem_descriptor(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "build"
            with self.assertRaisesRegex(ValueError, "E214 .*descriptor 3"):
                build(checked(FIXTURES / "wasi-files.crk"), out, target="wasm", wasi=True, wasi_socket=True)
            self.assertFalse((out / "module.wasm").exists())

    def test_clang_reused_output_follows_the_selected_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "build"
            for socket in (False, True, False):
                with self.subTest(socket=socket):
                    build(checked(FIXTURES / "stream-net.crk"), out, target="wasm", optimize=True,
                          wasi=socket, wasi_socket=socket)
                    imports = wasm_imports((out / "module.wasm").read_bytes())
                    names = {name for _, name in imports}
                    if socket:
                        self.assertTrue(all(module == WASI_MODULE for module, _ in imports))
                        self.assertTrue({"fd_fdstat_get", "fd_close", "sock_recv", "sock_send"} <= names)
                    else:
                        self.assertEqual(names, {"net_take", "net_close", "net_read", "net_write"})
