use std::io::{self, Read};
use std::process::ExitCode;

const INPUT_LIMIT: usize = 64 * 1024 * 1024;

fn read_input() -> Option<Vec<u8>> {
    let mut data = Vec::new();
    io::stdin().lock().take(INPUT_LIMIT as u64 + 1).read_to_end(&mut data).ok()?;
    (data.len() <= INPUT_LIMIT).then_some(data)
}

/// Each LF-separated piece is 1..10 ASCII digits whose value fits in u32;
/// a final LF ends the last piece instead of opening one.
fn parse(data: &[u8]) -> Option<Vec<u32>> {
    let body = data.strip_suffix(b"\n").unwrap_or(data);
    if data.is_empty() {
        return Some(Vec::new());
    }
    let mut values = Vec::with_capacity(body.iter().filter(|&&b| b == b'\n').count() + 1);
    for piece in body.split(|&b| b == b'\n') {
        if piece.is_empty() || piece.len() > 10 {
            return None;
        }
        let mut n = 0u64;
        for &b in piece {
            if !b.is_ascii_digit() {
                return None;
            }
            n = n * 10 + u64::from(b - b'0');
        }
        values.push(u32::try_from(n).ok()?);
    }
    Some(values)
}

fn radix_pass(source: &[u32], target: &mut [u32], shift: u32) {
    let mut counts = [0usize; 256];
    for &v in source {
        counts[((v >> shift) & 255) as usize] += 1;
    }
    let mut total = 0;
    for c in counts.iter_mut() {
        let count = *c;
        *c = total;
        total += count;
    }
    for &v in source {
        let bucket = ((v >> shift) & 255) as usize;
        target[counts[bucket]] = v;
        counts[bucket] += 1;
    }
}

fn main() -> ExitCode {
    let Some(mut values) = read_input().as_deref().and_then(parse) else {
        println!("error");
        return ExitCode::FAILURE;
    };
    let mut scratch = vec![0u32; values.len()];
    radix_pass(&values, &mut scratch, 0);
    radix_pass(&scratch, &mut values, 8);
    radix_pass(&values, &mut scratch, 16);
    radix_pass(&scratch, &mut values, 24);
    let (mut distinct, mut digest) = (0u64, 0u64);
    for (i, &v) in values.iter().enumerate() {
        if i == 0 || v != values[i - 1] {
            distinct += 1;
            digest = (digest * 31 + u64::from(v)) % 1_000_000_007;
        }
    }
    let min = values.first().copied().unwrap_or(0);
    let max = values.last().copied().unwrap_or(0);
    println!("count {} distinct {} min {} max {} digest {}", values.len(), distinct, min, max, digest);
    ExitCode::SUCCESS
}
