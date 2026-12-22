"""Private child process. The interpreter receives the checked session grants."""
from contextlib import ExitStack
from pathlib import Path
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import program
from crank_lang.frontend.frontend import Fault, error_messages
from crank_lang.interpreter.runtime import Interpreter, Result


def write(data):
    data = memoryview(data)
    while data:
        data = data[os.write(1, data):]


def main(path):
    request = {'--request': 1, '--batch': 2, '--udp': 3}.get(sys.argv[2] if len(sys.argv) > 2 else '', 0)
    args = sys.argv[3 if request else 2:]
    scratch = args[:1] == ['--scratch-files']
    if scratch:
        args = args[1:]
    clock = args[:1] == ['--clock']
    pipes = tuple(map(int, args[1:] if clock else args))
    if pipes and (len(pipes) != 2 or min(pipes) <= 2 or pipes[0] == pipes[1]):
        raise ValueError('invalid network pipe grant')
    typed = program(path, 'native', bool(pipes), scratch, clock)
    vm = Interpreter(typed, lambda text: write((text + '\n').encode()), limit=50_000_000,
                     input_reader=lambda n: os.read(0, n), byte_writer=write)
    with ExitStack() as resources:
        if pipes:
            def opened(handle, mode):
                if os.name == 'nt':
                    import msvcrt
                    flags = os.O_BINARY | (os.O_RDONLY if mode == 'rb' else os.O_WRONLY)
                    handle = msvcrt.open_osfhandle(handle, flags)
                os.set_inheritable(handle, False)
                return resources.enter_context(os.fdopen(handle, mode, buffering=0))
            vm.network_request = request
            vm.network_grant = opened(pipes[0], 'rb'), opened(pipes[1], 'wb')
        result = vm.run()
    if isinstance(result, Result):
        if result.error is not None:
            messages = error_messages(typed.records, typed.functions['main'].attrs['return'])
            message = result.error if messages is None else messages[result.error.tag - 1]
            write((str(message) + '\n').encode())
            return 1
        result = result.value
    return result or 0


if __name__ == '__main__':
    try:
        sys.exit(main(Path(sys.argv[1])))
    except (OSError, ValueError, Fault) as exc:
        sys.exit(f'connected stream: {exc}')
