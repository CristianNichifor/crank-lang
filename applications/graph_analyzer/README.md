# Graph analyzer prototype

Run with `python3 uni.py run applications/graph_analyzer/main.uni`. The program reads stdin and reports distinct node and edge counts plus whether the directed graph contains a cycle:

```text
nodes 3 edges 2 cycle false
```

Each nonblank line has the form `[horizontal space]identifier[horizontal space]->[horizontal space]identifier[horizontal space]`. Identifiers are ASCII `[A-Za-z_][A-Za-z0-9_]*`. Blank lines and LF or CRLF endings are accepted. Duplicate nodes and edges are collapsed. Malformed input reports the first offending byte offset; a missing token at end of input reports the input length.

The program reads the complete stdin buffer before checking its accepted-input limit of 1 MiB; the limit does not bound transient memory while reading. The graph is capped at 256 distinct nodes and 1,024 distinct edges. Oversized input has its own diagnostic. Graph-capacity and operational failures use the operation-failed diagnostic; they are not reported as syntax errors. The model owns node names and uses a string-keyed map plus deduplicated numeric edges. Cycle detection uses an explicit DFS frame stack and does not recurse. It scans the edge list while visiting nodes, so this is a bounded prototype rather than a large-graph implementation.

`oracle.py` is the Python reference model. Run focused checks from the repository root:

```sh
python3 -m unittest tests.test_graph_analyzer
python3 uni.py test applications/graph_analyzer/main.uni
```
