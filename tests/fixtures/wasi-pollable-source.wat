;; Give the test host a real WASI pollable independent of the read deadline.
(component
  (import "wasi:io/poll@0.2.3" (instance $poll
    (export "pollable" (type (sub resource)))))
  (alias export $poll "pollable" (type $item))
  (import "wasi:clocks/monotonic-clock@0.2.3" (instance $clock
    (export "pollable" (type $timer (eq $item)))
    (export "subscribe-duration" (func (param "when" u64) (result (own $timer))))))
  (alias export $clock "subscribe-duration" (func $subscribe))
  (core func $start (canon lower (func $subscribe)))
  (func (export "start") (param "when" u64) (result (own $item))
    (canon lift (core func $start))))
