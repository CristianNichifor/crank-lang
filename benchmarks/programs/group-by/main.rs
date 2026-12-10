use std::collections::HashMap;
use std::io::{self, Read};
use std::process::ExitCode;

const INPUT_LIMIT: usize = 64 * 1024 * 1024;
const KEY_LIMIT: usize = 16;

fn read_input() -> Option<Vec<u8>> {
    let mut data = Vec::new();
    io::stdin().lock().take(INPUT_LIMIT as u64 + 1).read_to_end(&mut data).ok()?;
    (data.len() <= INPUT_LIMIT).then_some(data)
}

struct Summary {
    rows: u64,
    groups: usize,
    total: u64,
    top: u64,
    squares: u64,
}

fn key_byte(b: u8) -> bool {
    b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_'
}

// "key,value": key 1..16 bytes of [a-z0-9_], value 1..10 digits within u32.
fn parse_row(line: &[u8]) -> Option<(&[u8], u64)> {
    let comma = line.iter().position(|&b| b == b',')?;
    let (key, digits) = (&line[..comma], &line[comma + 1..]);
    if key.is_empty() || key.len() > KEY_LIMIT || !key.iter().all(|&b| key_byte(b)) {
        return None;
    }
    if digits.is_empty() || digits.len() > 10 {
        return None;
    }
    let mut value = 0u64;
    for &b in digits {
        if !b.is_ascii_digit() {
            return None;
        }
        value = value * 10 + u64::from(b - b'0');
    }
    (value <= u64::from(u32::MAX)).then_some((key, value))
}

fn group(data: &[u8]) -> Option<Summary> {
    let mut groups: HashMap<&[u8], (u64, u64)> = HashMap::with_capacity(1024);
    let (mut rows, mut total, mut top, mut squares) = (0u64, 0u64, 0u64, 0u64);
    let body = data.strip_suffix(b"\n").unwrap_or(data);
    if !data.is_empty() {
        for line in body.split(|&b| b == b'\n') {
            let (key, value) = parse_row(line)?;
            let entry = groups.entry(key).or_insert((0, 0));
            entry.0 += 1;
            entry.1 += value;
            rows += 1;
            total += value;
            squares += 2 * entry.0 - 1;
            top = top.max(entry.1);
        }
    }
    Some(Summary { rows, groups: groups.len(), total, top, squares })
}

fn main() -> ExitCode {
    let Some(data) = read_input() else {
        println!("error");
        return ExitCode::FAILURE;
    };
    match group(&data) {
        Some(s) => {
            println!("rows {} groups {} total {} top {} squares {}", s.rows, s.groups, s.total, s.top, s.squares);
            ExitCode::SUCCESS
        }
        None => {
            println!("error");
            ExitCode::FAILURE
        }
    }
}
