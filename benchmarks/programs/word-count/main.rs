use std::collections::HashMap;
use std::io::{self, Read};
use std::process::ExitCode;

const INPUT_LIMIT: usize = 64 * 1024 * 1024;

fn read_input() -> Option<Vec<u8>> {
    let mut data = Vec::new();
    io::stdin().lock().take(INPUT_LIMIT as u64 + 1).read_to_end(&mut data).ok()?;
    (data.len() <= INPUT_LIMIT).then_some(data)
}

struct Summary {
    words: u64,
    distinct: usize,
    most: u32,
    squares: u64,
}

fn count(data: &[u8]) -> Option<Summary> {
    let mut counts: HashMap<&[u8], u32> = HashMap::with_capacity(1024);
    let (mut words, mut most, mut squares) = (0u64, 0u32, 0u64);
    for word in data.split(|b| matches!(b, b' ' | b'\n' | b'\t' | b'\r')) {
        if word.is_empty() {
            continue;
        }
        if word.iter().any(|&b| !(33..=126).contains(&b)) {
            return None;
        }
        let seen = counts.entry(word).or_insert(0);
        *seen += 1;
        words += 1;
        squares += 2 * u64::from(*seen) - 1;
        most = most.max(*seen);
    }
    Some(Summary { words, distinct: counts.len(), most, squares })
}

fn main() -> ExitCode {
    let Some(data) = read_input() else {
        println!("error");
        return ExitCode::FAILURE;
    };
    match count(&data) {
        Some(s) => {
            println!("words {} distinct {} max {} squares {}", s.words, s.distinct, s.most, s.squares);
            ExitCode::SUCCESS
        }
        None => {
            println!("error");
            ExitCode::FAILURE
        }
    }
}
