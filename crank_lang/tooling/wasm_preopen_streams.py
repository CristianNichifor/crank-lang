"""Lend a pair of file streams to HeldFilter using a trusted host's WASI 0.2 preopens."""
from contextlib import ExitStack, contextmanager, nullcontext

from crank_lang.tooling import wasm_held_streams as held


# This adapter lives in its own component. Only the host sees the directory
# list and the file descriptors. The filter gets the same stream borrows as
# it would for stdin and stdout.
_FILES = """(component
  (import "wasi:io/streams@0.2.3" (instance $streams
    (export "input-stream" (type (sub resource)))
    (export "output-stream" (type (sub resource)))))
  (alias export $streams "input-stream" (type $input))
  (alias export $streams "output-stream" (type $output))
  (import "wasi:filesystem/types@0.2.3" (instance $fs
    (export "input-stream" (type $in (eq $input)))
    (export "output-stream" (type $out (eq $output)))
    (export "descriptor" (type $fd (sub resource)))
    (type $kind (enum "unknown" "block-device" "character-device" "directory" "fifo"
                      "symbolic-link" "regular-file" "socket"))
    (export "descriptor-type" (type $file-type (eq $kind)))
    (type $path (flags "symlink-follow"))
    (export "path-flags" (type $paths (eq $path)))
    (type $open (flags "create" "directory" "exclusive" "truncate"))
    (export "open-flags" (type $opens (eq $open)))
    (type $descriptor (flags "read" "write" "file-integrity-sync" "data-integrity-sync"
                             "requested-write-sync" "mutate-directory"))
    (export "descriptor-flags" (type $rights (eq $descriptor)))
    (type $code (enum "access" "would-block" "already" "bad-descriptor" "busy"
      "deadlock" "quota" "exist" "file-too-large" "illegal-byte-sequence" "in-progress"
      "interrupted" "invalid" "io" "is-directory" "loop" "too-many-links" "message-size"
      "name-too-long" "no-device" "no-entry" "no-lock" "insufficient-memory"
      "insufficient-space" "not-directory" "not-empty" "not-recoverable" "unsupported"
      "no-tty" "no-such-device" "overflow" "not-permitted" "pipe" "read-only"
      "invalid-seek" "text-file-busy" "cross-device"))
    (export "error-code" (type $err (eq $code)))
    (type $date (record (field "seconds" u64) (field "nanoseconds" u32)))
    (export "datetime" (type $datetime (eq $date)))
    (type $stat (record (field "type" $file-type) (field "link-count" u64) (field "size" u64)
      (field "data-access-timestamp" (option $datetime))
      (field "data-modification-timestamp" (option $datetime))
      (field "status-change-timestamp" (option $datetime))))
    (export "descriptor-stat" (type $metadata (eq $stat)))
    (export "[method]descriptor.stat-at" (func (param "self" (borrow $fd))
      (param "path-flags" $paths) (param "path" string) (result (result $metadata (error $err)))))
    (export "[method]descriptor.get-type" (func (param "self" (borrow $fd))
      (result (result $file-type (error $err)))))
    (export "[method]descriptor.open-at" (func (param "self" (borrow $fd))
      (param "path-flags" $paths) (param "path" string) (param "open-flags" $opens)
      (param "flags" $rights) (result (result (own $fd) (error $err)))))
    (export "[method]descriptor.read-via-stream" (func (param "self" (borrow $fd))
      (param "offset" u64) (result (result (own $in) (error $err)))))
    (export "[method]descriptor.write-via-stream" (func (param "self" (borrow $fd))
      (param "offset" u64) (result (result (own $out) (error $err)))))))
  (alias export $fs "descriptor" (type $descriptor))
  (alias export $fs "descriptor-stat" (type $metadata))
  (alias export $fs "descriptor-type" (type $kind))
  (alias export $fs "error-code" (type $error))
  (import "wasi:filesystem/preopens@0.2.3" (instance $preopens
    (export "descriptor" (type $dir (eq $descriptor)))
    (export "get-directories" (func (result (list (tuple (own $dir) string)))))))
  (alias export $preopens "get-directories" (func $directories))
  (alias export $fs "[method]descriptor.stat-at" (func $stat))
  (alias export $fs "[method]descriptor.get-type" (func $type))
  (alias export $fs "[method]descriptor.open-at" (func $open))
  (alias export $fs "[method]descriptor.read-via-stream" (func $read))
  (alias export $fs "[method]descriptor.write-via-stream" (func $write))

  ;; An indirect result starts at offset 0. The preopen list and its UTF-8
  ;; names, or one incoming filename, occupy the rest of a single page.
  (core module $scratch
    (memory (export "memory") 1 1)
    (global $next (mut i32) (i32.const 8))
    (func (export "alloc") (param i32 i32 i32 i32) (result i32)
      (local $ptr i32)
      (if (local.get 0) (then unreachable))
      (local.set $ptr (i32.and (i32.add (global.get $next) (i32.const 3)) (i32.const -4)))
      (if (i32.gt_u (local.get 3) (i32.sub (i32.const 65536) (local.get $ptr))) (then unreachable))
      (global.set $next (i32.add (local.get $ptr) (local.get 3)))
      local.get $ptr)
    (func (export "reset") (param i32) (global.set $next (i32.const 8))))
  (core instance $mem (instantiate $scratch))
  (alias core export $mem "memory" (core memory $memory))
  (alias core export $mem "alloc" (core func $alloc))
  (alias core export $mem "reset" (core func $reset))
  (core func $dirs (canon lower (func $directories) (memory $memory) (realloc $alloc)))
  (core func $stat-at (canon lower (func $stat) (memory $memory)))
  (core func $get-type (canon lower (func $type) (memory $memory)))
  (core func $open-at (canon lower (func $open) (memory $memory)))
  (core func $input-stream (canon lower (func $read) (memory $memory)))
  (core func $output-stream (canon lower (func $write) (memory $memory)))
  (core func $end (canon resource.drop $descriptor))
  (core module $bridge
    (import "host" "dirs" (func $dirs (param i32)))
    (import "host" "stat" (func $stat (param i32 i32 i32 i32 i32)))
    (import "host" "type" (func $type (param i32 i32)))
    (import "host" "open" (func $open (param i32 i32 i32 i32 i32 i32 i32)))
    (import "host" "read" (func $read (param i32 i64 i32)))
    (import "host" "write" (func $write (param i32 i64 i32)))
    (import "host" "end" (func $end (param i32)))
    (func (export "directories") (result i32)
      i32.const 0 call $dirs i32.const 0)
    ;; No symlink-follow. Input is read-only. Output requires create +
    ;; exclusive and write, so even aliases of the input cannot truncate it.
    (func (export "open") (param i32 i32 i32 i32) (result i32)
      local.get 0 i32.const 0 local.get 1 local.get 2
      i32.const 5 i32.const 0 local.get 3 select
      i32.const 2 i32.const 1 local.get 3 select
      i32.const 0 call $open local.get 0 call $end i32.const 0)
    ;; stat-at consumes the name before writing the indirect result over
    ;; the same scratch space.
    (func (export "lookup") (param i32 i32 i32) (result i32)
      local.get 0 i32.const 0 local.get 1 local.get 2 i32.const 0 call $stat
      local.get 0 call $end i32.const 0)
    (func (export "kind") (param i32) (result i32)
      local.get 0 i32.const 0 call $type local.get 0 call $end i32.const 0)
    (func (export "input") (param i32) (result i32)
      local.get 0 i64.const 0 i32.const 0 call $read local.get 0 call $end i32.const 0)
    (func (export "output") (param i32) (result i32)
      local.get 0 i64.const 0 i32.const 0 call $write local.get 0 call $end i32.const 0))
  (core instance $host
    (export "stat" (func $stat-at)) (export "type" (func $get-type))
    (export "dirs" (func $dirs)) (export "open" (func $open-at))
    (export "read" (func $input-stream)) (export "write" (func $output-stream))
    (export "end" (func $end)))
  (core instance $app (instantiate $bridge (with "host" (instance $host))))
  (func (export "directories") (result (list (tuple (own $descriptor) string)))
    (canon lift (core func $app "directories") (memory $memory) (post-return $reset)))
  (func (export "open") (param "directory" (borrow $descriptor)) (param "name" string)
    (param "create" bool) (result (result (own $descriptor) (error $error)))
    (canon lift (core func $app "open") (memory $memory) (realloc $alloc) (post-return $reset)))
  (func (export "lookup") (param "directory" (borrow $descriptor)) (param "name" string)
    (result (result $metadata (error $error)))
    (canon lift (core func $app "lookup") (memory $memory) (realloc $alloc) (post-return $reset)))
  (func (export "kind") (param "file" (borrow $descriptor))
    (result (result $kind (error $error)))
    (canon lift (core func $app "kind") (memory $memory)))
  (func (export "input") (param "file" (borrow $descriptor))
    (result (result (own $input) (error $error)))
    (canon lift (core func $app "input") (memory $memory)))
  (func (export "output") (param "file" (borrow $descriptor))
    (result (result (own $output) (error $error)))
    (canon lift (core func $app "output") (memory $memory))))"""


class FileStreamError(Exception):
    """Keep the original WASI filesystem error separate from transfer progress."""

    def __init__(self, operation, code):
        self.operation = operation
        self.code = code
        super().__init__(f'{operation} failed with {code}')


@contextmanager
def preopened_streams(engine, linker, store, *, input_dir, input_name, output_dir, output_name):
    """Yield input and output owners for use as HeldFilter borrows in this block.

    Name each preopen by its exact guest label. Supply single filenames in
    trusted directories. The WASI preopen list, including names and padding,
    must fit in 65528 bytes. Output creation is exclusive. A failed transfer
    leaves any created file in place, possibly empty or partially written.
    The host must dispose of the store after a trap.
    """
    _check_names(input_name, output_name)
    files = _instantiate(engine, linker, store, _FILES)
    with _streams(store, files, input_dir, input_name, output_dir, output_name) as pair:
        yield pair


def _instantiate(engine, linker, store, wat):
    import wasmtime
    from wasmtime import component

    return linker.instantiate(store, component.Component(engine, wasmtime.wat2wasm(wat)))


def _check_names(input_name, output_name):
    for name in (input_name, output_name):
        if (not isinstance(name, str) or name in ('', '.', '..') or any(c in name for c in '/\\:\0')
                or len(name) > 65528 or len(name.encode('utf-8')) > 65528):
            raise ValueError('expected a single filename within the preopen')


@contextmanager
def _owners(store):
    """Release component resources in reverse acquisition order, including on setup errors."""
    import wasmtime

    with ExitStack() as owners:
        def remember(resource):
            def release(exc_type, exc, traceback):
                try:
                    resource.drop(store)
                except wasmtime.WasmtimeError:
                    # A trapped component can retain a borrow. Keep the
                    # original failure and let Store teardown reclaim it.
                    if exc is None or isinstance(exc, _SetupStopped):
                        raise
            owners.push(release)
            return resource

        yield remember


@contextmanager
def _streams(store, files, input_dir, input_name, output_dir, output_name, checkpoint=lambda: None):
    with _owners(store) as remember:
        checkpoint()
        directories = held._call(store, files, 'directories')
        for directory, _ in directories:
            remember(directory)

        def select(label):
            matches = [directory for directory, name in directories if name == label]
            if len(matches) != 1:
                raise ValueError(f'expected exactly one WASI preopen named {label!r}')
            return matches[0]

        def acquire(method, *args):
            checkpoint()
            result = held._call(store, files, method, *args)
            if isinstance(result, str):
                raise FileStreamError(method, result)
            return remember(result)

        source_dir = select(input_dir)
        destination_dir = select(output_dir)
        # Even a read-only open of a FIFO can wait indefinitely for a writer.
        checkpoint()
        entry = held._call(store, files, 'lookup', source_dir, input_name)
        if isinstance(entry, str):
            raise FileStreamError('lookup', entry)
        if entry.type == 'symbolic-link':
            raise FileStreamError('lookup', 'loop')
        if entry.type != 'regular-file':
            raise ValueError(f'expected a regular input file, got {entry.type}')
        source = acquire('open', source_dir, input_name, False)
        # Inspect the opened descriptor so a rename cannot race the check.
        checkpoint()
        kind = held._call(store, files, 'kind', source)
        if kind.tag == 'err':
            raise FileStreamError('kind', kind.payload)
        if kind.payload != 'regular-file':
            raise ValueError(f'expected a regular input file, got {kind.payload}')
        reader = acquire('input', source)
        destination = acquire('open', destination_dir, output_name, True)
        writer = acquire('output', destination)
        checkpoint()
        yield reader, writer


# Setup must check the caller's pollable before creating any file. Keep
# this import out of sessions built without cancellation.
_READY = """(component
  (import "wasi:io/poll@0.2.3" (instance $poll
    (export "pollable" (type $item (sub resource)))
    (export "[method]pollable.ready" (func (param "self" (borrow $item)) (result bool)))))
  (alias export $poll "pollable" (type $item))
  (alias export $poll "[method]pollable.ready" (func $ready))
  (core func $check (canon lower (func $ready)))
  (core func $end (canon resource.drop $item))
  (core module $bridge
    (import "host" "check" (func $check (param i32) (result i32)))
    (import "host" "end" (func $end (param i32)))
    (func (export "ready") (param i32) (result i32)
      local.get 0 call $check local.get 0 call $end))
  (core instance $host (export "check" (func $check)) (export "end" (func $end)))
  (core instance $app (instantiate $bridge (with "host" (instance $host))))
  (func (export "ready") (param "item" (borrow $item)) (result bool)
    (canon lift (core func $app "ready"))))"""


class _SetupStopped(Exception):
    pass


class PreopenedFilter:
    """Reuse a fixed set of components for sequential requests in one store."""

    def __init__(self, engine, linker, store, binary):
        self._filter = held.HeldFilter(engine, linker, store, binary, drain_on_cancel=True)
        self._files = _instantiate(engine, linker, store, _FILES)
        if self._filter.cancellable:
            self._poll = _instantiate(engine, linker, store, _READY)

    def transfer(self, *, input_dir, input_name, output_dir, output_name,
                 limit, timeout_ms, frames=1, cancel=None):
        """Use one deadline from preopen lookup through the last flush."""
        _check_names(input_name, output_name)
        adapter = self._filter
        deadline = adapter._deadline(limit, timeout_ms, frames, cancel)

        def checkpoint():
            if held.monotonic_ns() >= deadline:
                raise _SetupStopped('deadline')
            if cancel is not None:
                if held._call(adapter.store, self._poll, 'ready', cancel):
                    raise _SetupStopped('cancelled')
                if held.monotonic_ns() >= deadline:
                    raise _SetupStopped('deadline')

        try:
            with _streams(adapter.store, self._files, input_dir, input_name,
                          output_dir, output_name, checkpoint) as (source, destination):
                return adapter._transfer_until(source, destination, limit, deadline, frames, cancel)
        except _SetupStopped as stopped:
            return held.Progress(0, 0, str(stopped))


# Keep the input owner alive until the cancellation subscription is dropped.
# The transform has no access to this stream, including its buffered bytes.
_CANCEL_STDIN = """(component
  (import "wasi:io/poll@0.2.3" (instance $poll
    (export "pollable" (type (sub resource)))))
  (alias export $poll "pollable" (type $item))
  (import "wasi:io/streams@0.2.3" (instance $streams
    (export "pollable" (type $signal (eq $item)))
    (export "input-stream" (type $stream (sub resource)))
    (export "[method]input-stream.subscribe"
      (func (param "self" (borrow $stream)) (result (own $signal))))))
  (alias export $streams "input-stream" (type $input))
  (alias export $streams "[method]input-stream.subscribe" (func $subscribe))
  (import "wasi:cli/stdin@0.2.3" (instance $stdin
    (export "input-stream" (type $in (eq $input)))
    (export "get-stdin" (func (result (own $in))))))
  (alias export $stdin "get-stdin" (func $get))
  (core func $source (canon lower (func $get)))
  (core func $watch (canon lower (func $subscribe)))
  (core func $end (canon resource.drop $input))
  (core module $bridge
    (import "host" "watch" (func $watch (param i32) (result i32)))
    (import "host" "end" (func $end (param i32)))
    (func (export "subscribe") (param i32) (result i32)
      local.get 0 call $watch local.get 0 call $end))
  (core instance $host (export "watch" (func $watch)) (export "end" (func $end)))
  (core instance $app (instantiate $bridge (with "host" (instance $host))))
  (func (export "source") (result (own $input)) (canon lift (core func $source)))
  (func (export "subscribe") (param "source" (borrow $input)) (result (own $item))
    (canon lift (core func $app "subscribe"))))"""


@contextmanager
def _stdin_signal(engine, linker, store):
    instance = _instantiate(engine, linker, store, _CANCEL_STDIN)
    with _owners(store) as remember:
        source = remember(held._call(store, instance, 'source'))
        yield remember(held._call(store, instance, 'subscribe', source))


def transfer_files(engine, linker, store, config, binary, args):
    """Only inherit stdin for an explicitly requested cancellation signal."""
    src, name, dst, output = args.preopen_files
    try:
        # Older bindings took permission enums. Never let a positional
        # boolean silently select unrelated rights on such a host.
        config.preopen_dir(src, 'source', fs_mutable=False)
        config.preopen_dir(dst, 'target', fs_mutable=True)
    except (AttributeError, TypeError) as error:
        raise ValueError('--preopen-files requires Wasmtime directory permissions (tested with wasmtime==51.0.0)') from error
    if args.cancel_stdin:
        config.inherit_stdin()
    store.set_wasi(config)
    adapter = PreopenedFilter(engine, linker, store, binary)
    try:
        signal = _stdin_signal(engine, linker, store) if args.cancel_stdin else nullcontext()
        with signal as cancel:
            return adapter.transfer(input_dir='source', input_name=name, output_dir='target', output_name=output,
                                    limit=args.limit, timeout_ms=args.timeout_ms, frames=args.frames, cancel=cancel)
    except FileStreamError as error:
        raise ValueError(f'WASI filter filesystem: {error}') from error
