# Graph analyzer prototype

Run with `python3 uni.py run applications/graph_analyzer/main.uni`. The program reads stdin and reports distinct node and edge counts plus whether the directed graph contains a cycle:

```text
nodes 3 edges 2 cycle false
```

Each nonblank line has the form `[horizontal space]identifier[horizontal space]->[horizontal space]identifier[horizontal space]`. Identifiers are ASCII `[A-Za-z_][A-Za-z0-9_]*`. Blank lines and LF or CRLF endings are accepted. Duplicate nodes and edges are collapsed. Malformed input reports the first offending byte offset; a missing token at end of input reports the input length.

The program reads the complete stdin buffer before checking its accepted-input limit of 1 MiB; the limit does not bound transient memory while reading. Oversized input has its own diagnostic. Graph storage grows geometrically and has no fixed node or edge count; allocation failures use the operation-failed diagnostic and are not reported as syntax errors. The model owns node names in a string-keyed map and stores outgoing adjacency in forward-star arrays. Cycle detection uses an explicit DFS frame stack, does not recurse, and runs in O(V+E). Construction deduplicates edges by scanning the source node's outgoing list, so constructing many distinct edges from one source can take O(E²). Map lookup performance depends on its hash distribution; no adversarial constant-time guarantee is made. As with other collections, allocation may fail before exhausting the 1 MiB input budget.

`oracle.py` is the Python reference model. Run focused checks from the repository root:

```sh
python3 -m unittest tests.test_graph_analyzer
python3 uni.py test applications/graph_analyzer/main.uni
```
