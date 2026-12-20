"""Lend a pair of file streams to HeldFilter using a trusted host's WASI 0.2 preopens."""
from contextlib import ExitStack, contextmanager

from crank_lang.tooling.wasm_held_streams import _call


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
  (alias export $fs "descriptor-type" (type $kind))
  (alias export $fs "error-code" (type $error))
  (import "wasi:filesystem/preopens@0.2.3" (instance $preopens
    (export "descriptor" (type $dir (eq $descriptor)))
    (export "get-directories" (func (result (list (tuple (own $dir) string)))))))
  (alias export $preopens "get-directories" (func $directories))
  (alias export $fs "[method]descriptor.get-type" (func $type))
  (alias export $fs "[method]descriptor.open-at" (func $open))
  (alias export $fs "[method]descriptor.read-via-stream" (func $read))
  (alias export $fs "[method]descriptor.write-via-stream" (func $write))

  ;; Bytes 0..7 hold one indirect result. The preopen list and its UTF-8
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
  (core func $get-type (canon lower (func $type) (memory $memory)))
  (core func $open-at (canon lower (func $open) (memory $memory)))
  (core func $input-stream (canon lower (func $read) (memory $memory)))
  (core func $output-stream (canon lower (func $write) (memory $memory)))
  (core func $end (canon resource.drop $descriptor))
  (core module $bridge
    (import "host" "dirs" (func $dirs (param i32)))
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
    (func (export "kind") (param i32) (result i32)
      local.get 0 i32.const 0 call $type local.get 0 call $end i32.const 0)
    (func (export "input") (param i32) (result i32)
      local.get 0 i64.const 0 i32.const 0 call $read local.get 0 call $end i32.const 0)
    (func (export "output") (param i32) (result i32)
      local.get 0 i64.const 0 i32.const 0 call $write local.get 0 call $end i32.const 0))
  (core instance $host
    (export "type" (func $get-type))
    (export "dirs" (func $dirs)) (export "open" (func $open-at))
    (export "read" (func $input-stream)) (export "write" (func $output-stream))
    (export "end" (func $end)))
  (core instance $app (instantiate $bridge (with "host" (instance $host))))
  (func (export "directories") (result (list (tuple (own $descriptor) string)))
    (canon lift (core func $app "directories") (memory $memory) (post-return $reset)))
  (func (export "open") (param "directory" (borrow $descriptor)) (param "name" string)
    (param "create" bool) (result (result (own $descriptor) (error $error)))
    (canon lift (core func $app "open") (memory $memory) (realloc $alloc) (post-return $reset)))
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
    import wasmtime
    from wasmtime import component

    for name in (input_name, output_name):
        if (not isinstance(name, str) or name in ('', '.', '..') or any(c in name for c in '/\\:\0')
                or len(name.encode('utf-8')) > 65528):
            raise ValueError('expected a single filename within the preopen')
    files = linker.instantiate(store, component.Component(engine, wasmtime.wat2wasm(_FILES)))
    with ExitStack() as owners:
        def remember(resource):
            def release(exc_type, exc, traceback):
                try:
                    resource.drop(store)
                except wasmtime.WasmtimeError:
                    # A trapped component can retain a borrow. Keep the
                    # original failure and let Store teardown reclaim it.
                    if exc is None:
                        raise
            owners.push(release)
            return resource

        directories = _call(store, files, 'directories')
        for directory, _ in directories:
            remember(directory)

        def select(label):
            matches = [directory for directory, name in directories if name == label]
            if len(matches) != 1:
                raise ValueError(f'expected exactly one WASI preopen named {label!r}')
            return matches[0]

        def acquire(method, *args):
            result = _call(store, files, method, *args)
            if isinstance(result, str):
                raise FileStreamError(method, result)
            return remember(result)

        source_dir = select(input_dir)
        destination_dir = select(output_dir)
        source = acquire('open', source_dir, input_name, False)
        # Inspect the opened descriptor so a rename cannot race the check.
        kind = _call(store, files, 'kind', source)
        if kind.tag == 'err':
            raise FileStreamError('kind', kind.payload)
        if kind.payload != 'regular-file':
            raise ValueError(f'expected a regular input file, got {kind.payload}')
        reader = acquire('input', source)
        destination = acquire('open', destination_dir, output_name, True)
        writer = acquire('output', destination)
        yield reader, writer
