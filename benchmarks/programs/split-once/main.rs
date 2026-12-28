use std::io::{self, Read, Write};
use std::process::ExitCode;

fn checksum(bytes: &[u8]) -> u64 {
    bytes.iter().fold(0u64, |sum, &b| sum.wrapping_add(b.into()))
}

fn main() -> ExitCode {
    let mut data = Vec::new();
    if data.try_reserve(65536).is_err() || io::stdin().lock().read_to_end(&mut data).is_err() {
        return ExitCode::FAILURE;
    }

    let (mut matched, mut missing) = (0u64, 0u64);
    let (mut left_bytes, mut right_bytes) = (0u64, 0u64);
    let (mut left_sum, mut right_sum) = (0u64, 0u64);
    // Keep the final empty line after LF and any later '=' bytes in the value.
    for line in data.split(|&b| b == b'\n') {
        let Some(at) = line.iter().position(|&b| b == b'=') else {
            missing += 1;
            continue;
        };
        let left = &line[..at];
        let right = &line[at + 1..];
        matched += 1;
        left_bytes += left.len() as u64;
        right_bytes += right.len() as u64;
        left_sum = left_sum.wrapping_add(checksum(left));
        right_sum = right_sum.wrapping_add(checksum(right));
    }

    match writeln!(
        io::stdout().lock(),
        "{matched} {missing} {left_bytes} {right_bytes} {left_sum} {right_sum}"
    ) {
        Ok(()) => ExitCode::SUCCESS,
        Err(_) => ExitCode::FAILURE,
    }
}
