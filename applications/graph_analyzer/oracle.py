"""Reference model for the bounded graph analyzer edge-list format."""

def syntax_error(data: bytes):
    if len(data) > 1_048_576:
        return 1_048_576
    def alpha(c): return 65 <= c <= 90 or 97 <= c <= 122 or c == 95
    def tail(c): return alpha(c) or 48 <= c <= 57
    def hspace(c): return c in (32, 9)
    p = 0
    while p < len(data):
        start = p
        while p < len(data) and hspace(data[p]): p += 1
        if p < len(data) and data[p] not in (10, 13):
            if not alpha(data[p]): return p
            p += 1
            while p < len(data) and tail(data[p]): p += 1
            while p < len(data) and hspace(data[p]): p += 1
            if p >= len(data) or data[p] != 45: return p
            p += 1
            if p >= len(data) or data[p] != 62: return p
            p += 1
            while p < len(data) and hspace(data[p]): p += 1
            if p >= len(data) or not alpha(data[p]): return p
            p += 1
            while p < len(data) and tail(data[p]): p += 1
            while p < len(data) and hspace(data[p]): p += 1
            if p < len(data) and data[p] not in (10, 13): return p
        if p < len(data) and data[p] == 13:
            if p + 1 >= len(data) or data[p + 1] != 10: return p
            p += 1
        if p < len(data) and data[p] == 10: p += 1
        if p == start: return p
    return None

def analyze(data: bytes):
    bad = syntax_error(data)
    if bad is not None: raise ValueError(f"invalid syntax at byte {bad}")
    if len(data) > 1_048_576: raise ValueError("input exceeds 1048576 bytes")
    nodes, edges = set(), set()
    for raw in data.splitlines():
        line = raw.strip(b" \t")
        if line:
            a, b = [part.strip(b" \t") for part in line.split(b"->")]
            nodes.update((a, b)); edges.add((a, b))
    if len(nodes) > 256 or len(edges) > 1024:
        raise ValueError("graph limit exceeded")
    adj = {n: [] for n in nodes}
    for a, b in edges: adj[a].append(b)
    state = {}
    for root in sorted(nodes):
        if state.get(root, 0): continue
        state[root] = 1
        stack = [(root, iter(adj[root]))]
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                state[node] = 2; stack.pop()
            elif state.get(child, 0) == 1:
                return len(nodes), len(edges), True
            elif state.get(child, 0) == 0:
                state[child] = 1; stack.append((child, iter(adj[child])))
    return len(nodes), len(edges), False
