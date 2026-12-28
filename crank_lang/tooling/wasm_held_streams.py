"""Host adapter for a Crank byte filter over two borrowed WASI 0.2 streams."""
from dataclasses import dataclass
import json
import os
import select
import stat
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic_ns, sleep

from crank_lang.backends.shared.wasm_input_component import MAX_CHUNK, encode_filter
from crank_lang.backends.shared.wasm_output_component import encode_borrowed_writer


# Only the CLI host obtains standard streams. The two transfer components
# require the host to pass explicit resource borrows for each call.
_STDIO = """(component
  (import "wasi:io/streams@0.2.3" (instance $streams
    (export "input-stream" (type (sub resource)))
    (export "output-stream" (type (sub resource)))))
  (alias export $streams "input-stream" (type $input))
  (alias export $streams "output-stream" (type $output))
  (import "wasi:cli/stdin@0.2.3" (instance $stdin
    (export "input-stream" (type $stream (eq $input)))
    (export "get-stdin" (func (result (own $stream))))))
  (import "wasi:cli/stdout@0.2.3" (instance $stdout
    (export "output-stream" (type $stream (eq $output)))
    (export "get-stdout" (func (result (own $stream))))))
  (alias export $stdin "get-stdin" (func $get-in))
  (alias export $stdout "get-stdout" (func $get-out))
  (core func $in (canon lower (func $get-in)))
  (core func $out (canon lower (func $get-out)))
  (func (export "input") (result (own $input)) (canon lift (core func $in)))
  (func (export "output") (result (own $output)) (canon lift (core func $out))))"""


def build_filter(source, *, backend='direct', cancellable=False, read_some=False):
    """Compile and wrap a Crank export without exposing any host import to it."""
    if backend not in ('direct', 'clang'):
        raise ValueError('expected direct or clang')
    compiler = Path(__file__).resolve().parents[2] / 'crank'
    with tempfile.TemporaryDirectory() as folder:
        command = [sys.executable, str(compiler), 'build', str(Path(source).resolve()), '--target', 'wasm',
                   '--wasm-backend', backend, '--component', '-o', folder]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise ValueError(result.stderr or result.stdout)
        output = Path(folder)
        entry = json.loads((output / 'module.json').read_text(encoding='utf-8')).get('transform', {})
        if not (entry.get('c_export') and entry.get('params') == ['u8'] and entry.get('return') == 'u8'):
            raise ValueError('expected export extern "C" fn transform(byte: u8) -> u8')
        return encode_filter((output / 'module.wasm').read_bytes(), cancel=cancellable, read_some=read_some)


@dataclass(frozen=True)
class Progress:
    consumed: int
    accepted: int
    status: str


def _call(store, instance, name, *args):
    function = instance.get_func(store, name)
    result = function(store, *args)
    function.post_return(store)
    return result


def _pipe_waiter(fd):
    """Bound Linux pipe backpressure without changing shared descriptor flags."""
    if sys.platform != 'linux' or not stat.S_ISFIFO(os.fstat(fd).st_mode):
        return None
    # The CLI must be the exclusive writer. With POLLOUT, one whole frame
    # fits in the pipe even if the WASI provider uses a blocking write.
    if MAX_CHUNK > select.PIPE_BUF:
        raise ValueError('WASI frame size exceeds the pipe atomic write limit')
    poller = select.poll()
    poller.register(fd, select.POLLOUT)

    def wait(deadline):
        remaining = deadline - monotonic_ns()
        if remaining <= 0:
            return 'deadline'
        events = poller.poll((remaining + 999_999) // 1_000_000)
        if not events:
            return 'deadline'
        flags = events[0][1]
        if flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
            return 'closed'
        return None

    return wait


class HeldFilter:
    """The host owns the store, stream handles, deadline and execution budget."""
    def __init__(self, engine, linker, store, binary, *, wait_output=None, drain_on_cancel=False):
        from wasmtime import component

        self.store = store
        self.wait_output = wait_output
        self.reader = linker.instantiate(store, component.Component(engine, binary))
        params = self.reader.get_func(store, 'run').type(store).params
        self.cancellable = any(name == 'cancel' for name, _ in params)
        drain = self.cancellable and drain_on_cancel
        writer = encode_borrowed_writer(resume_flush=True, cancel=self.cancellable, flush_each_write=drain)
        self.writer = linker.instantiate(store, component.Component(engine, writer))
        self.drain = None
        if drain:
            confirm = encode_borrowed_writer(resume_flush=True)
            self.drain = linker.instantiate(store, component.Component(engine, confirm))

    def _confirm_cancelled_prefix(self, destination, deadline, consumed, accepted):
        # The file owner will be dropped on return. Wait for its outstanding
        # flush without repeating the write or borrowing the signalled token.
        while True:
            remaining = deadline - monotonic_ns()
            if remaining <= 0:
                return 'deadline'
            check = _call(self.store, self.drain, 'run', remaining, b'', destination)
            if check.status != 'would-block':
                return 'cancelled' if check.status == 'complete' else check.status
            yield Progress(consumed, accepted, 'would-block')

    def steps(self, source, destination, limit, timeout_ms, *, frames=1, cancel=None):
        """Yield cumulative progress on backpressure and once on termination.

        Resume the same iterator to preserve the pending bytes and deadline.
        No guest borrow survives a yield. Keep both host owners available
        exclusively until the iterator terminates or the caller closes it.
        """
        deadline = self._deadline(limit, timeout_ms, frames, cancel)
        yield from self._steps_until(source, destination, limit, deadline, frames, cancel)

    def _deadline(self, limit, timeout_ms, frames, cancel):
        if type(limit) is not int or not 1 <= limit <= MAX_CHUNK:
            raise ValueError(f'limit must be 1..{MAX_CHUNK}')
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 60_000:
            raise ValueError('timeout must be 1..60000 ms')
        if type(frames) is not int or frames < 1:
            raise ValueError('frames must be a positive integer')
        if self.cancellable != (cancel is not None):
            raise ValueError('supply a cancellation pollable exactly when built with cancellable=True')
        return monotonic_ns() + timeout_ms * 1_000_000

    def _steps_until(self, source, destination, limit, deadline, frames, cancel):
        cancellation = (cancel,) if self.cancellable else ()
        consumed = accepted = 0
        for _ in range(frames):
            prefix = bytearray()
            while True:
                remaining = deadline - monotonic_ns()
                if remaining <= 0:
                    yield Progress(consumed, accepted, 'deadline')
                    return
                read = _call(self.store, self.reader, 'run', remaining, limit - len(prefix), source, *cancellation)
                consumed += len(read.data)
                if read.status == 'would-block':
                    prefix.extend(read.data)
                    yield Progress(consumed, accepted, 'would-block')
                    continue
                if read.status not in ('complete', 'closed'):
                    yield Progress(consumed, accepted, read.status)
                    return
                eof = read.status == 'closed'
                if prefix:
                    prefix.extend(read.data)
                    pending = bytes(prefix)
                else:
                    pending = read.data
                break

            if pending:
                # The read call has returned and released all borrows. Only
                # complete frames and short EOF frames reach the transform.
                pending = _call(self.store, self.reader, 'apply', pending)
                # Wasmtime's inherited stdout can advertise WASI credit even
                # when the underlying pipe is full. Wait before borrowing.
                if self.wait_output is not None:
                    stopped = self.wait_output(deadline)
                    if stopped:
                        yield Progress(consumed, accepted, stopped)
                        return
                # A partially accepted frame must finish before another read.
                # An empty suffix after backpressure checks only flush status.
                offset = 0
                while True:
                    remaining = deadline - monotonic_ns()
                    if remaining <= 0:
                        yield Progress(consumed, accepted, 'deadline')
                        return
                    sent = _call(self.store, self.writer, 'run', remaining, pending[offset:], *cancellation, destination)
                    offset += sent.accepted
                    accepted += sent.accepted
                    if sent.status == 'would-block':
                        yield Progress(consumed, accepted, 'would-block')
                        continue
                    if sent.status != 'complete':
                        status = sent.status
                        if status == 'cancelled' and offset and self.drain is not None:
                            status = yield from self._confirm_cancelled_prefix(
                                destination, deadline, consumed, accepted)
                        yield Progress(consumed, accepted, status)
                        return
                    break
            if eof:
                yield Progress(consumed, accepted, 'eof')
                return
        yield Progress(consumed, accepted, 'complete')

    def transfer(self, source, destination, limit, timeout_ms, *, frames=1, cancel=None):
        """Run synchronously, backing off when a ready stream cannot progress."""
        deadline = self._deadline(limit, timeout_ms, frames, cancel)
        return self._transfer_until(source, destination, limit, deadline, frames, cancel)

    def _transfer_until(self, source, destination, limit, deadline, frames, cancel):
        for progress in self._steps_until(source, destination, limit, deadline, frames, cancel):
            if progress.status != 'would-block':
                return progress
            sleep(0.001)


def run_filter(args, parser):
    """Compile first, then lend streams to a bounded WASI session."""
    if args.cancel_stdin and args.preopen_files is None:
        parser.error('--cancel-stdin requires --preopen-files')
    if args.preopen_files is not None:
        if args.allow_stdin or args.allow_stdout:
            parser.error('--preopen-files excludes --allow-stdin and --allow-stdout')
        from .wasm_preopen_streams import _check_names
        src, name, dst, output = args.preopen_files
        if not src or not dst:
            raise ValueError('--preopen-files requires two explicit directory paths')
        _check_names(name, output)
    elif not (args.allow_stdin and args.allow_stdout):
        parser.error('both --allow-stdin and --allow-stdout are required without --preopen-files')
    if args.frames < 1:
        raise ValueError('--frames must be a positive integer')
    if not 1 <= args.limit <= MAX_CHUNK:
        raise ValueError(f'--limit must be 1..{MAX_CHUNK}')
    if not 1 <= args.timeout_ms <= 60_000:
        raise ValueError('--timeout-ms must be 1..60000')
    try:
        import wasmtime
        from wasmtime import component
    except ImportError as error:
        raise ValueError('run-wasi-filter requires the Wasmtime Python bindings (python3 -m pip install wasmtime==51.0.0)') from error
    if not hasattr(component.Linker, 'add_wasip2'):
        raise ValueError('run-wasi-filter requires WASI 0.2 support in Wasmtime (tested with wasmtime==51.0.0)')
    binary = build_filter(args.file, backend=args.wasm_backend, read_some=args.read_some, cancellable=args.cancel_stdin)
    try:
        progress = _transfer_session(wasmtime, component, binary, args)
    except (wasmtime.WasmtimeError, wasmtime.Trap) as error:
        raise ValueError(f'WASI filter failed: {error}') from error
    print(json.dumps(vars(progress)), file=sys.stderr)
    return 0 if progress.status in ('complete', 'eof') and progress.consumed == progress.accepted else 1


def _transfer_session(wasmtime, component, binary, args):
    options = wasmtime.Config()
    options.consume_fuel = True
    engine = wasmtime.Engine(options)
    linker = component.Linker(engine)
    linker.add_wasip2()
    with wasmtime.Store(engine) as store:
        store.set_fuel(20_000_000)
        config = wasmtime.WasiConfig()
        if args.preopen_files is not None:
            from .wasm_preopen_streams import transfer_files
            return transfer_files(engine, linker, store, config, binary, args)
        config.inherit_stdin()
        config.inherit_stdout()
        store.set_wasi(config)
        adapter = HeldFilter(engine, linker, store, binary, wait_output=_pipe_waiter(1))
        streams = linker.instantiate(store, component.Component(engine, wasmtime.wat2wasm(_STDIO)))
        source = _call(store, streams, 'input')
        destination = _call(store, streams, 'output')
        # A trap can leave an outstanding borrow in the component instance.
        # Let the enclosing Store close everything on that path. An explicit
        # resource drop would fail and obscure the original trap.
        progress = adapter.transfer(source, destination, args.limit, args.timeout_ms, frames=args.frames)
        destination.drop(store)
        source.drop(store)
        return progress
