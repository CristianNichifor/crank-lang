import os;

// Read one byte past any valid count, including its optional LF.
fn read_count() -> i64 {
    var input: u8[>..] = [];
    if !read_stdin(input, 4) { return -1; }
    var end = input.len;
    if end == 0 { return -1; }
    if input[end - 1] == 10 { end -= 1; }
    if end == 0 || end > 2 { return -1; }

    var count: i64 = 0;
    for i in end {
        let byte = input[i];
        if byte < 48 || byte > 57 { return -1; }
        let digit: i64 = byte - 48;
        count = count * 10 + digit;
    }
    if count > 20 { return -1; }
    return count;
}

struct Node { left: u32, right: u32 }

// One contiguous arena per tree. Build in preorder, so child index zero
// is reserved for absent children and the root is always at slot zero.
recursive fn build(nodes: Node[..]&, depth: i64) -> u32 {
    let index = nodes.len as u32;
    nodes.push(Node { 0, 0 });
    if depth > 0 {
        let left = build(nodes, depth - 1);
        let right = build(nodes, depth - 1);
        nodes[index] = Node { left, right };
    }
    return index;
}

recursive fn check(nodes: Node[:], index: u32) -> i64 {
    let node = nodes[index];
    if node.left == 0 { return 1; }
    return 1 + check(nodes, node.left) + check(nodes, node.right);
}

fn capacity_for(depth: i64) -> i64 {
    return (1 << (depth + 1)) - 1;
}

fn tree_check(depth: i64) -> i64 {
    var nodes: Node[..] = [..capacity_for(depth)];
    let root = build(nodes, depth);
    return check(nodes, root);
}

fn main() {
    let n = read_count();
    if n < 4 {
        print("error");
        exit(1);
    }
    let stretch = tree_check(n + 1);
    print("stretch tree of depth ", n + 1, " check ", stretch);

    var long_lived: Node[..] = [..capacity_for(n)];
    let root = build(long_lived, n);
    var depth: i64 = 4;
    while depth <= n {
        let iterations: i64 = 1 << (n - depth + 4);
        var total: i64 = 0;
        for i in iterations {
            total += tree_check(depth);
        }
        print(iterations, " trees of depth ", depth, " check ", total);
        depth += 2;
    }
    print("long lived tree of depth ", n, " check ", check(long_lived, root));
}
