//! CrankScope Rust peer. One reusable PAX page, with a fixed column stride.
use std::io::{self, Read, Write};
use std::process::ExitCode;

const COLUMNS: usize = 1500;
const CHUNK_ROWS: usize = 65536;
const PAGE_ROWS: usize = 256;
const MAX_ROWS: usize = 100_000_000;

#[derive(Default)]
struct Totals {
    rows: usize,
    chunks: usize,
    pages: usize,
    selected: usize,
    sum: u64,
    weighted: u64,
}

fn read_rows() -> Option<usize> {
    // At most nine digits and LF. Read one more byte to reject trailing data.
    let mut input = Vec::new();
    io::stdin().lock().take(11).read_to_end(&mut input).ok()?;
    let digits = input.strip_suffix(b"\n")?;
    if digits.is_empty() || digits[0] == b'0' || !digits.iter().all(u8::is_ascii_digit) {
        return None;
    }
    let rows = std::str::from_utf8(digits).ok()?.parse::<usize>().ok()?;
    (rows <= MAX_ROWS).then_some(rows)
}

fn fill_page(page: &mut [u64], first: usize, count: usize) {
    for (c, column) in page.chunks_exact_mut(PAGE_ROWS).enumerate() {
        for (i, cell) in column[..count].iter_mut().enumerate() {
            *cell = (((first + i) * 17 + c * 31 + 7) % 1024) as u64;
        }
    }
}

fn scan_page(page: &[u64], count: usize, out: &mut Totals) {
    let mut selected = [false; PAGE_ROWS];
    for i in 0..count {
        selected[i] = page[i] < 256;
        out.selected += selected[i] as usize;
    }
    for (c, column) in page.chunks_exact(PAGE_ROWS).enumerate() {
        let mut sum = 0u64;
        let mut matched = 0u64;
        for (&value, &keep) in column[..count].iter().zip(&selected) {
            sum += value;
            if keep {
                matched += value;
            }
        }
        out.sum += sum;
        out.weighted += matched * (c as u64 + 1);
    }
    out.rows += count;
    out.pages += 1;
}

fn main() -> ExitCode {
    let Some(rows) = read_rows() else {
        return ExitCode::FAILURE;
    };
    let mut page = vec![0u64; COLUMNS * PAGE_ROWS];
    let mut out = Totals::default();
    while out.rows < rows {
        let end = (out.rows + CHUNK_ROWS).min(rows);
        while out.rows < end {
            let count = (end - out.rows).min(PAGE_ROWS);
            fill_page(&mut page, out.rows, count);
            scan_page(&page, count, &mut out);
        }
        out.chunks += 1;
    }
    let mut stdout = io::stdout().lock();
    let result = writeln!(
        stdout,
        "{}\n{}\n{}\n{}\n{}\n{}\n{}",
        out.rows, COLUMNS, out.chunks, out.pages, out.selected, out.sum, out.weighted
    );
    if result.and_then(|_| stdout.flush()).is_ok() {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
