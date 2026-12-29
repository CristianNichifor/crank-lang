# Graph analyzer prototype

Run with `./crank run applications/graph_analyzer/main.crk`. The program reads stdin and reports distinct node and edge counts plus whether the directed graph contains a cycle:

```text
nodes 3 edges 2 cycle false
```

Each nonblank line has the form `[horizontal space]identifier[horizontal space]->[horizontal space]identifier[horizontal space]`. Identifiers are ASCII `[A-Za-z_][A-Za-z0-9_]*`. Blank lines and LF or CRLF endings are accepted. Duplicate nodes and edges are collapsed. Malformed input reports the first offending byte offset; a missing token at end of input reports the input length.

The input buffer starts at 4 KiB and doubles as it fills up to 1 MiB. At that limit the program reads
one extra byte separately. EOF accepts an exact fit. An extra byte reports `error: input exceeds 1048576 bytes`
before syntax checking and leaves the rest of the stream unread. A short read can be followed by more data.
Read and allocation failures report `error: operation failed`. The input limit excludes graph storage and
the temporary overlap of old and new buffers during growth.

The model interns names in a string-keyed map. A `core:key_set` of ordered node ID pairs detects duplicates
without scanning the source node's outgoing list. For example, `a->b` and `b->a` form two distinct edges
and a cycle. The adjacency arrays only store the first occurrence of each edge. If an array cannot grow,
the insertion rolls back so that a retry can still add the edge.

With well-distributed hashes, construction takes expected linear time in the input size, including for a
single source with many targets. Collisions can make lookups slower. The edge index uses O(E) extra space.
The iterative depth-first search follows the adjacency arrays in O(V+E) time without recursion.

`oracle.py` is the Python reference model. Run focused checks from the repository root:

```sh
python3 -m unittest tests.test_graph_analyzer
./crank test applications/graph_analyzer/main.crk
```
