"""Native test coverage of emitted user statements, independent of interpreter sites."""
from crank_lang.tooling.coverage import STATEMENT_KINDS, is_arm_test, is_user_file, percent, place, ranges, shown


class NativeLines:
    def __init__(self, name):
        self.name = shown(name)
        self.paths = {}
        self.slots = {}
        self.executed = set()

    def emitter(self, base):
        lines = self

        class Instrumented(base):
            def emit_statement(self, n, file_group=None, previous=None):
                if n.kind in STATEMENT_KINDS and n.token is not None and not is_arm_test(n):
                    slot = lines.slot(*place(n.token))
                    if slot is not None:
                        self.line(f"if (crank_test_hits) __atomic_store_n(crank_test_hits + {slot}, 1, __ATOMIC_RELAXED);")
                super().emit_statement(n, file_group, previous)

            def generate(self):
                source, manifest = super().generate()
                # Define the pointer in the same translation unit as the probes.
                return ("""static unsigned char *crank_test_hits;
void crank_set_test_hits(unsigned char *hits) { crank_test_hits = hits; }
""" + source, manifest)

        return Instrumented

    def slot(self, file, line):
        if file not in self.paths:
            self.paths[file] = shown(file or self.name) if is_user_file(file) else None
        path = self.paths[file]
        if path is not None:
            return self.slots.setdefault((path, line), len(self.slots))

    def collect(self, data):
        if len(data) != max(1, len(self.slots)) or any(bit > 1 for bit in data):
            raise ValueError("invalid native coverage bitmap")
        self.executed.update(site for site, index in self.slots.items() if data[index])

    def report(self):
        files = []
        for file in sorted(set(path for path, _ in self.slots), key=lambda path: (path != self.name, path)):
            own = [site for site in self.slots if site[0] == file]
            missed = sorted(line for _, line in set(own) - self.executed)
            files.append(dict(file=file, lines=len(own), covered=len(own)-len(missed), missed=missed))
        return dict(lines=len(self.slots), covered=len(self.executed), files=files)


def render(result):
    total, covered = result["lines"], result["covered"]
    yield f"native coverage: {covered}/{total} emitted statement lines ({percent(covered, total)}%)"
    for entry in result["files"]:
        missing = "; not run: " + ranges(entry["missed"]) if entry["missed"] else ""
        yield f"  {entry['file']}: {entry['covered']}/{entry['lines']}{missing}"
