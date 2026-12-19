;; Give the test host a real WASI pollable independent of the transfer deadline.
(component
  (import "wasi:io/poll@0.2.3" (instance $poll
    (export "pollable" (type $item (sub resource)))
    (export "[method]pollable.block" (func (param "self" (borrow $item))))))
  (alias export $poll "pollable" (type $item))
  (import "wasi:clocks/monotonic-clock@0.2.3" (instance $clock
    (export "pollable" (type $timer (eq $item)))
    (export "subscribe-duration" (func (param "when" u64) (result (own $timer))))))
  (alias export $clock "subscribe-duration" (func $subscribe))
  (alias export $poll "[method]pollable.block" (func $block))
  (core func $wait (canon lower (func $block)))
  (core func $start (canon lower (func $subscribe)))
  (func (export "start") (param "when" u64) (result (own $item))
    (canon lift (core func $start)))
  ;; Return an already-signalled owner without relying on a host sleep.
  (core module $source
    (import "host" "start" (func $start (param i64) (result i32)))
    (import "host" "wait" (func $wait (param i32)))
    (func (export "signalled") (result i32) (local $owner i32)
      i64.const 0 call $start local.tee $owner call $wait local.get $owner))
  (core instance $host (export "start" (func $start)) (export "wait" (func $wait)))
  (core instance $app (instantiate $source (with "host" (instance $host))))
  (func (export "signalled") (result (own $item))
    (canon lift (core func $app "signalled"))))
