use std::io::{self, Read, Write};
use std::process::ExitCode;

fn read_rounds() -> Option<u32> {
    let mut input = Vec::with_capacity(16);
    io::stdin().lock().take(16).read_to_end(&mut input).ok()?;
    let digits = input.strip_suffix(b"\n").unwrap_or(&input);
    if digits.is_empty() || digits.len() > 9 {
        return None;
    }
    let mut n = 0u32;
    for &byte in digits {
        if !byte.is_ascii_digit() {
            return None;
        }
        n = n * 10 + u32::from(byte - b'0');
    }
    (n <= 100_000_000).then_some(n)
}

fn main() -> ExitCode {
    let Some(rounds) = read_rounds() else {
        let _ = writeln!(io::stdout().lock(), "error");
        return ExitCode::FAILURE;
    };

    let mut fnv64 = 14_695_981_039_346_656_037u64;
    let mut fnv32 = 2_166_136_261u32;
    let mut h64 = 0u64;
    let mut h32 = 0u32;
    for word in 0..rounds {
        let byte = word & 255;
        fnv64 = (fnv64 ^ u64::from(byte)).wrapping_mul(1_099_511_628_211);
        fnv32 = (fnv32 ^ byte).wrapping_mul(16_777_619);
        h64 = h64
            .wrapping_add(u64::from(word).wrapping_mul(14_029_467_366_897_019_727))
            .rotate_left(31)
            .wrapping_mul(11_400_714_785_074_694_791);
        h32 = h32
            .wrapping_add(word.wrapping_mul(2_246_822_519))
            .rotate_left(13)
            .wrapping_mul(2_654_435_761);
    }

    match writeln!(io::stdout().lock(), "{fnv64} {fnv32} {h64} {h32}") {
        Ok(()) => ExitCode::SUCCESS,
        Err(_) => ExitCode::FAILURE,
    }
}
