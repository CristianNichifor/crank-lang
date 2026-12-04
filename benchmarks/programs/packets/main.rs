use std::io::{self, Read};
use std::process::ExitCode;

const INPUT_LIMIT: usize = 64 * 1024 * 1024;

#[derive(Default)]
struct Report {
    frames: usize,
    payload_bytes: usize,
    by_tag: [usize; 3],
    digest: u32,
}

fn summarize(data: &[u8]) -> Result<Report, &'static str> {
    let mut report = Report {
        digest: 1,
        ..Report::default()
    };
    let mut offset = 0;
    while offset < data.len() {
        let remaining = data.len() - offset;
        if remaining < 3 {
            return Err("truncated frame");
        }
        let tag = data[offset];
        if !(1..=3).contains(&tag) {
            return Err("invalid tag");
        }
        let length = usize::from(u16::from_le_bytes([data[offset + 1], data[offset + 2]]));
        if remaining < length + 4 {
            return Err("truncated frame");
        }

        let trailer = offset + 3 + length;
        let mut sum = 0u32;
        for &byte in &data[offset..trailer] {
            sum += u32::from(byte);
            report.digest = (report.digest * 257 + u32::from(byte)) % 65521;
        }
        let checksum = u32::from(data[trailer]);
        if sum % 256 != checksum {
            return Err("checksum mismatch");
        }
        report.digest = (report.digest * 257 + checksum) % 65521;
        report.frames += 1;
        report.payload_bytes += length;
        report.by_tag[usize::from(tag - 1)] += 1;
        offset = trailer + 1;
    }
    Ok(report)
}

fn run() -> Result<Report, &'static str> {
    let mut data = Vec::new();
    io::stdin()
        .lock()
        .take(INPUT_LIMIT as u64 + 1)
        .read_to_end(&mut data)
        .map_err(|_| "input read failed")?;
    if data.len() > INPUT_LIMIT {
        return Err("allocation failed");
    }
    summarize(&data)
}

fn main() -> ExitCode {
    match run() {
        Ok(r) => {
            println!(
                "frames {} bytes {} tags {} {} {} digest {}",
                r.frames, r.payload_bytes, r.by_tag[0], r.by_tag[1], r.by_tag[2], r.digest
            );
            ExitCode::SUCCESS
        }
        Err(error) => {
            println!("{}", error);
            ExitCode::FAILURE
        }
    }
}
