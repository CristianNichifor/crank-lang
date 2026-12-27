// Streaming port of applications/log_summary. Only service names must be printable ASCII.
use std::cmp::Reverse;
use std::collections::HashMap;
use std::fs::File;
use std::io::{self, Read, Write};
use std::process::ExitCode;

const CHUNK: usize = 65536;
const REPORTED: usize = 5;

#[derive(Default)]
struct Service {
    first: usize,
    count: u64,
    errors: u64,
    total: u64,
    longest: u32,
}

#[derive(Default)]
struct Summary {
    services: HashMap<Vec<u8>, Service>,
    malformed: u64,
    first: Vec<(u64, &'static str)>,
}

fn blank(byte: u8) -> bool {
    matches!(byte, b' ' | b'\t' | b'\r')
}

fn duration(field: &[u8]) -> Result<u32, &'static str> {
    let digits = match field {
        [] => return Err("duration is missing"),
        [b'+' | b'-', tail @ ..] => tail,
        _ => field,
    };
    if digits.is_empty() {
        return Err("duration: bad character");
    }
    // A bad digit takes precedence even after the value exceeds u32::MAX.
    let mut value = 0u64;
    for &byte in digits {
        if !byte.is_ascii_digit() {
            return Err("duration: bad character");
        }
        value = (10 * value + u64::from(byte - b'0')).min(1 << 32);
    }
    if value > u64::from(u32::MAX) || (field[0] == b'-' && value != 0) {
        return Err("duration: value out of range");
    }
    Ok(value as u32)
}

impl Summary {
    fn add(&mut self, line: &[u8]) -> Result<(), &'static str> {
        let mut fields = line.split(|&b| blank(b)).filter(|field| !field.is_empty());
        let Some(time) = fields.next() else {
            return Ok(());
        };
        let shape = b"0000-00-00T00:00:00Z";
        if time.len() != shape.len()
            || !time.iter().zip(shape).all(|(&b, &s)| match s {
                b'0' => b.is_ascii_digit(),
                _ => b == s,
            })
        {
            return Err("time is not YYYY-MM-DDTHH:MM:SSZ");
        }
        let failed = match fields.next().unwrap_or_default() {
            b"ERROR" => true,
            b"INFO" | b"WARN" | b"DEBUG" => false,
            _ => return Err("level is not DEBUG, INFO, WARN or ERROR"),
        };
        let name = fields.next().unwrap_or_default();
        if !(1..=64).contains(&name.len()) || !name.iter().all(u8::is_ascii_graphic) {
            return Err("service is not 1 to 64 printable characters");
        }
        let millis = duration(fields.next().unwrap_or_default())?;
        if fields.next().is_none() {
            return Err("message is missing");
        }

        let first = self.services.len();
        let service = match self.services.get_mut(name) {
            Some(found) => found,
            None => self.services.entry(name.to_vec()).or_insert_with(|| Service {
                first,
                ..Service::default()
            }),
        };
        service.count += 1;
        service.errors += u64::from(failed);
        service.total += u64::from(millis);
        service.longest = service.longest.max(millis);
        Ok(())
    }

    fn line(&mut self, number: u64, bytes: &[u8], too_long: bool) {
        let result = if too_long {
            Err("line too long")
        } else {
            self.add(bytes)
        };
        if let Err(why) = result {
            self.malformed += 1;
            if self.first.len() < REPORTED {
                self.first.push((number, why));
            }
        }
    }

    fn read(&mut self, mut input: impl Read) -> io::Result<()> {
        let mut chunk = [0u8; CHUNK];
        let mut used = 0;
        let mut number = 1;
        let mut skipping = false;
        loop {
            let got = match input.read(&mut chunk[used..]) {
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                other => other?,
            };
            if got == 0 {
                self.line(number, &chunk[..used], skipping);
                return Ok(());
            }
            let end = used + got;
            let mut start = 0;
            // Only scan new bytes. The carried prefix has no newline.
            for (offset, &byte) in chunk[used..end].iter().enumerate() {
                if byte == b'\n' {
                    let at = used + offset;
                    self.line(number, &chunk[start..at], skipping);
                    skipping = false;
                    number += 1;
                    start = at + 1;
                }
            }
            used = end - start;
            if used == CHUNK {
                skipping = true;
            }
            if skipping {
                used = 0;
            } else if start != 0 {
                chunk.copy_within(start..end, 0);
            }
        }
    }

    fn write(&self, mut out: impl Write) -> io::Result<()> {
        let width = self.services.keys().map(Vec::len).max().unwrap_or(0).max(7);
        let mut rows: Vec<_> = self.services.iter().collect();
        rows.sort_unstable_by_key(|(_, s)| (Reverse(s.count), s.first));
        writeln!(
            out,
            "{:<width$}{:>10}{:>10}{:>14}{:>12}",
            "service", "count", "errors", "mean ms", "max ms"
        )?;
        for (name, s) in rows {
            let name = std::str::from_utf8(name).unwrap();
            let mean = (s.total * 10 + s.count / 2) / s.count;
            writeln!(
                out,
                "{name:<width$}{:>10}{:>10}{:>12}.{}{:>12}",
                s.count,
                s.errors,
                mean / 10,
                mean % 10,
                s.longest
            )?;
        }
        writeln!(out, "malformed lines: {}", self.malformed)?;
        for (number, why) in &self.first {
            writeln!(out, "  line {number}: {why}")?;
        }
        out.flush()
    }
}

fn run() -> io::Result<()> {
    let mut args = std::env::args_os().skip(1);
    let path = args.next();
    if args.next().is_some() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "usage: log_summary [FILE]",
        ));
    }
    let mut summary = Summary::default();
    match path {
        Some(file) => summary.read(File::open(file)?)?,
        None => summary.read(io::stdin().lock())?,
    }
    summary.write(io::BufWriter::new(io::stdout().lock()))
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("log_summary: {error}");
            ExitCode::FAILURE
        }
    }
}
