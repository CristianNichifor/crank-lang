"""Run only on the temporary workspace passed by test_parcel_workspace.py."""
from io import BytesIO
from pathlib import Path
import sys

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.lockfile import lock_command
from crank_lang.incremental.semantic_session import SemanticSession
from crank_lang.interpreter.runtime import Interpreter


def exercise(root):
    session = SemanticSession()
    members = ("quote", "compare")
    parcel = b"250\n500\r\n300"

    def run(member, expected, data=parcel, status=0):
        ir = session.compile(root / member / "main.crk")
        lines = []
        result = Interpreter(ir, lines.append, input_reader=BytesIO(data).read).run()
        assert result.error is None and result.value == status, result
        assert lines == expected, lines

    def reject(member, code):
        before = session.generation, session.hits, session.misses
        try:
            session.compile(root / member / "main.crk")
        except Fault as fault:
            assert fault.diagnostic.code == code, fault.diagnostic
        else:
            raise AssertionError(f"{member} reused stale output instead of reporting {code}")
        assert before == (session.generation, session.hits, session.misses)

    def lock(member, expected=0, *, update=False):
        path = root / member / "crank.lock"
        before = path.read_bytes()
        messages = []
        status = lock_command(path.parent, check=not update, out=messages.append)
        assert status == expected, messages
        after = path.read_bytes()
        if not update or status:
            assert after == before, messages
        return after

    # Start with explicit mappings, then hand the rates mapping to shipping.
    original = {m: lock(m) for m in members}
    configs = {m: (root / m / "crank.toml").read_text() for m in members}
    for member in members:
        direct = configs[member].replace('[resolution]\ntransitive = true', 'rates = "../rates"')
        assert direct != configs[member]
        (root / member / "crank.toml").write_text(direct)
        assert lock(member) == original[member]
    for direct in (True, False):
        if not direct:
            for member in members:
                (root / member / "crank.toml").write_text(configs[member])
                assert lock(member) == original[member]
        run("quote", ["625"])
        run("compare", ["separate 1500 together 625 saved 875"])
        hits = session.hits
        run("quote", [], b"3\n\n5", 2)
        run("compare", ["separate 0 together 0 saved 0"], b"")
        assert session.hits == hits + 2

    # A bad dependency mapping must invalidate both warm entries without a source edit.
    manifest = root / "shipping/crank.toml"
    valid = manifest.read_bytes()
    manifest.write_bytes(valid.replace(b"../rates", b"../absent"))
    for member in members:
        reject(member, "E296")
        lock(member, 2, update=True)
    manifest.write_bytes(valid)
    run("quote", ["625"])
    run("compare", ["separate 1500 together 625 saved 875"])

    # An edited indirect source requires separate approval from each entry.
    price = root / "rates/postage.crk"
    price.write_bytes(price.read_bytes().replace(b"= 125", b"= 150"))
    for member in members:
        lock(member, 1)
        reject(member, "E802")
    lock("shipping", 1)
    lock("shipping", update=True)
    reject("quote", "E802")
    lock("quote", update=True)
    run("quote", ["650"])
    run("quote", [], b"0\n", 2)
    reject("compare", "E802")
    lock("compare", update=True)
    run("compare", ["separate 1500 together 650 saved 850"])

    # Remove the old paths entirely. Each member still resolves the same pins.
    accepted = {m: lock(m) for m in members}
    root = root.rename(root.with_name("relocated workspace"))
    for member in members:
        assert lock(member) == accepted[member]
    run("quote", ["650"])
    run("compare", ["separate 1500 together 650 saved 850"])


if __name__ == "__main__":
    exercise(Path(sys.argv[1]))
