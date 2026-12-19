;; Isolated canonical ABI proof for a subset of wasi:io/poll@0.2.3.
;; The caller transfers an owned pollable to consume. ready borrows it;
;; resource.drop consumes the owner and invokes the resource destructor.
(component
  (type $poll-interface (instance
    (export "pollable" (type $pollable (sub resource)))
    (type $borrow-pollable (borrow $pollable))
    (export "[method]pollable.ready" (func (param "self" $borrow-pollable) (result bool)))
  ))
  (import "wasi:io/poll@0.2.3" (instance $poll (type $poll-interface)))
  (alias export $poll "pollable" (type $pollable))
  (alias export $poll "[method]pollable.ready" (func $ready))
  (core func $ready-lowered (canon lower (func $ready)))
  (core func $drop (canon resource.drop $pollable))

  (core module $guest
    (import "poll" "ready" (func $ready (param i32) (result i32)))
    (import "poll" "drop" (func $drop (param i32)))
    (func (export "consume") (param $resource i32) (result i32)
      local.get $resource
      call $ready
      local.get $resource
      call $drop)
  )
  (core instance $imports
    (export "ready" (func $ready-lowered))
    (export "drop" (func $drop)))
  (core instance $guest-instance (instantiate $guest (with "poll" (instance $imports))))
  (alias core export $guest-instance "consume" (core func $consume-core))
  (type $own-pollable (own $pollable))
  (func $consume (param "item" $own-pollable) (result bool)
    (canon lift (core func $consume-core)))
  (export "consume" (func $consume))
)
