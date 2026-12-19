;; Obtain the handle from the actual provider, including its resource type.
(component
  (import "wasi:io/poll@0.2.3" (instance $poll
    (export "pollable" (type $item (sub resource)))
    (export "[method]pollable.block" (func (param "self" (borrow $item))))
    (export "[method]pollable.ready" (func (param "self" (borrow $item)) (result bool)))))
  (alias export $poll "pollable" (type $pollable))
  (import "wasi:clocks/monotonic-clock@0.2.3" (instance $clock
    (export "pollable" (type $item (eq $pollable)))
    (export "subscribe-duration" (func (param "when" u64) (result (own $item))))))
  (alias export $clock "subscribe-duration" (func $subscribe))
  (alias export $poll "[method]pollable.block" (func $block))
  (alias export $poll "[method]pollable.ready" (func $ready))
  (core func $start (canon lower (func $subscribe)))
  (core func $wait (canon lower (func $block)))
  (core func $check (canon lower (func $ready)))
  (core func $drop (canon resource.drop $pollable))
  (core module $guest
    (import "host" "start" (func $start (param i64) (result i32)))
    (import "host" "wait" (func $wait (param i32)))
    (import "host" "check" (func $check (param i32) (result i32)))
    (import "host" "drop" (func $drop (param i32)))
    (func (export "run") (result i32) (local $owner i32)
      i64.const 1000000
      call $start
      local.tee $owner
      call $wait
      local.get $owner
      call $check
      local.get $owner
      call $drop))
  (core instance $host
    (export "start" (func $start))
    (export "wait" (func $wait))
    (export "check" (func $check))
    (export "drop" (func $drop)))
  (core instance $app (instantiate $guest (with "host" (instance $host))))
  (func (export "run") (result bool) (canon lift (core func $app "run"))))
