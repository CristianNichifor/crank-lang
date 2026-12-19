"""Private child process. The interpreter gets byte pipes only."""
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
    typed = program(path, 'native')
    vm = Interpreter(typed, lambda text: write((text + '\n').encode()), limit=50_000_000,
                     input_reader=lambda n: os.read(0, n), byte_writer=write)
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
