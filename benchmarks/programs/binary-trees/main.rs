use std::io::{self, Read};
use std::process::ExitCode;

const INPUT_LIMIT: usize = 64 * 1024 * 1024;

fn read_input() -> Option<Vec<u8>> {
    let mut data = Vec::new();
    io::stdin().lock().take(INPUT_LIMIT as u64 + 1).read_to_end(&mut data).ok()?;
    (data.len() <= INPUT_LIMIT).then_some(data)
}

/// Decimal digits with one optional trailing LF, at most `limit`.
fn parse_count(data: &[u8], max_digits: usize, limit: i64) -> Option<i64> {
    let digits = data.strip_suffix(b"\n").unwrap_or(data);
    if digits.is_empty() || digits.len() > max_digits {
        return None;
    }
    let mut n = 0i64;
    for &byte in digits {
        if !byte.is_ascii_digit() {
            return None;
        }
        n = n * 10 + i64::from(byte - b'0');
    }
    (n <= limit).then_some(n)
}

/// Index arena: one Vec per tree, preorder nodes, child 0 means none.
/// The links are 32-bit, as the ids of a slab in main.crk.
#[derive(Clone, Copy)]
struct Node {
    left: u32,
    right: u32,
}

fn build(nodes: &mut Vec<Node>, depth: i32) -> u32 {
    let index = nodes.len() as u32;
    nodes.push(Node { left: 0, right: 0 });
    if depth > 0 {
        let left = build(nodes, depth - 1);
        let right = build(nodes, depth - 1);
        nodes[index as usize] = Node { left, right };
    }
    index
}

fn check(nodes: &[Node], index: u32) -> i64 {
    let node = nodes[index as usize];
    if node.left == 0 {
        return 1;
    }
    1 + check(nodes, node.left) + check(nodes, node.right)
}

fn arena(depth: i32) -> Vec<Node> {
    Vec::with_capacity((1usize << (depth + 1)) - 1)
}

fn tree_check(depth: i32) -> i64 {
    let mut nodes = arena(depth);
    let root = build(&mut nodes, depth);
    check(&nodes, root)
}

fn main() -> ExitCode {
    let Some(n) = read_input().and_then(|d| parse_count(&d, 2, 20)).filter(|&n| n >= 4) else {
        println!("error");
        return ExitCode::FAILURE;
    };
    let n = n as i32;
    println!("stretch tree of depth {} check {}", n + 1, tree_check(n + 1));
    let mut long_lived = arena(n);
    let long_root = build(&mut long_lived, n);
    for depth in (4..=n).step_by(2) {
        let iterations = 1i32 << (n - depth + 4);
        let total: i64 = (0..iterations).map(|_| tree_check(depth)).sum();
        println!("{} trees of depth {} check {}", iterations, depth, total);
    }
    println!("long lived tree of depth {} check {}", n, check(&long_lived, long_root));
    ExitCode::SUCCESS
}
