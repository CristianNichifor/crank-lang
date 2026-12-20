"""Private Windows read probe. Requires stable, synchronous local disk files.

No CLI route. A host must guarantee exclusive ownership and no external
mutation through the wait. No cancellation, reopened handles or writes.
"""
from crank_lang.backends.c.backend import CBackend


class WindowsReadProbe(CBackend):
    task_file_target = "defined(_WIN32) && !defined(__wasm__)"

    def __init__(self, ir):
        super().__init__(ir)
        self.task_file_pair_experiment = True
        self.task_file_cancel_experiment = False

    def task_file_groups(self, fn):
        # The checked query admits fs.read and fs.read_at. The latter needs
        # a fresh CRT descriptor on Windows, so keep its entire scope serial.
        return {key: group for key, group in super().task_file_groups(fn).items()
                if all(len(self.ir.call_parts(spawn.children[0])[1]) == 2 for spawn in group[1:])}

    def task_file_identity(self):
        return self.runtime_text("c_process_windows_prelude.h") + "\n" + self.runtime_text("c_task_file_windows.h")
