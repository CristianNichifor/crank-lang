use std::io::{self, Read, Write};
use std::mem::size_of;
use std::process::ExitCode;

const BYTE_LIMIT: usize = 64 * 1024 * 1024;
const ALLOCATION_FAILED: &str = "allocation failed";
const MAX_BUCKETS: usize = 1 << 20;
const INITIAL_BUCKETS: usize = 8;
const HASH_MODULUS: u64 = 1_000_000_007;

struct Entry {
    section: Box<[u8]>,
    key: Box<[u8]>,
    value: Box<[u8]>,
}

// Chain element: the owned composite key (section, NUL, key) and the source index.
struct Slot {
    composite: Box<[u8]>,
    #[allow(dead_code)]
    index: usize,
}

struct Index {
    buckets: Vec<Vec<Slot>>,
    active: usize,
    count: usize,
}

struct Diagnostic {
    kind: &'static str,
    start: usize,
    end: usize,
}

enum Error {
    Config(Diagnostic),
    Runtime(&'static str),
}

struct Report {
    entries: usize,
    section_bytes: u64,
    key_bytes: u64,
    value_bytes: u64,
    digest: u32,
}

fn read_input() -> Result<Vec<u8>, &'static str> {
    let mut input = Vec::new();
    let mut reader = io::stdin().lock();
    let mut chunk = [0; 4096];
    loop {
        let remaining = BYTE_LIMIT - input.len();
        let wanted = chunk.len().min(remaining + 1);
        let count = reader
            .read(&mut chunk[..wanted])
            .map_err(|_| "input read failed")?;
        if count == 0 {
            return Ok(input);
        }
        if count > remaining {
            return Err(ALLOCATION_FAILED);
        }
        let needed = input.len() + count;
        if needed > input.capacity() {
            let target = (input.capacity() * 2)
                .max(needed)
                .max(chunk.len())
                .min(BYTE_LIMIT);
            input
                .try_reserve_exact(target - input.len())
                .map_err(|_| ALLOCATION_FAILED)?;
        }
        input.extend_from_slice(&chunk[..count]);
    }
}

fn skip_space(line: &[u8], mut i: usize) -> usize {
    while matches!(line.get(i), Some(b' ' | b'\t')) {
        i += 1;
    }
    i
}

fn name_start(byte: u8) -> bool {
    byte.is_ascii_alphabetic() || byte == b'_'
}

fn name_byte(byte: u8) -> bool {
    name_start(byte) || byte.is_ascii_digit() || byte == b'-'
}

fn unescape(byte: u8) -> Option<u8> {
    match byte {
        b'"' | b'\\' => Some(byte),
        b'n' => Some(b'\n'),
        b'r' => Some(b'\r'),
        b't' => Some(b'\t'),
        _ => None,
    }
}

struct Assignment<'a> {
    key: &'a [u8],
    key_at: usize,
    encoded: &'a [u8],
    decoded_len: usize,
}

enum Line<'a> {
    Ignored,
    Section(&'a [u8]),
    Pair(Assignment<'a>),
}

fn scan_line(line: &[u8], offset: usize) -> Result<Line<'_>, Diagnostic> {
    let syntax = |at: usize| Diagnostic {
        kind: "syntax",
        start: offset + at,
        end: offset + at + usize::from(at < line.len()),
    };
    if let Some(at) = line.iter().position(|&byte| byte == b'\r') {
        return Err(syntax(at));
    }
    let mut i = skip_space(line, 0);
    if matches!(line.get(i), None | Some(b'#')) {
        return Ok(Line::Ignored);
    }
    let header = line[i] == b'[';
    if header {
        i = skip_space(line, i + 1);
    }
    if !line.get(i).copied().is_some_and(name_start) {
        return Err(syntax(i));
    }
    let name_at = i;
    i += 1;
    while line.get(i).copied().is_some_and(name_byte) {
        i += 1;
    }
    let name = &line[name_at..i];
    i = skip_space(line, i);
    if header {
        if line.get(i) != Some(&b']') {
            return Err(syntax(i));
        }
        i = skip_space(line, i + 1);
        return if i == line.len() {
            Ok(Line::Section(name))
        } else {
            Err(syntax(i))
        };
    }
    if line.get(i) != Some(&b'=') {
        return Err(syntax(i));
    }
    i = skip_space(line, i + 1);
    if line.get(i) != Some(&b'"') {
        return Err(syntax(i));
    }
    i += 1;
    let contents = i;
    let mut decoded_len = 0;
    while let Some(&byte) = line.get(i) {
        match byte {
            b'"' => {
                let trailing = skip_space(line, i + 1);
                if trailing != line.len() {
                    return Err(syntax(trailing));
                }
                return Ok(Line::Pair(Assignment {
                    key: name,
                    key_at: offset + name_at,
                    encoded: &line[contents..i],
                    decoded_len,
                }));
            }
            b'\\' => {
                i += 1;
                if line.get(i).copied().and_then(unescape).is_none() {
                    return Err(Diagnostic {
                        kind: "invalid-escape",
                        start: offset + i - 1,
                        end: offset + i + usize::from(i < line.len()),
                    });
                }
            }
            0..=31 | 127 => return Err(syntax(i)),
            _ => {}
        }
        i += 1;
        decoded_len += 1;
    }
    Err(syntax(i))
}

fn field_storage(len: usize) -> Result<Vec<u8>, Error> {
    let mut out = Vec::new();
    out.try_reserve_exact(len)
        .map_err(|_| Error::Runtime(ALLOCATION_FAILED))?;
    Ok(out)
}

fn copy_field(source: &[u8]) -> Result<Box<[u8]>, Error> {
    let mut field = field_storage(source.len())?;
    field.extend_from_slice(source);
    Ok(field.into_boxed_slice())
}

fn decode_field(assignment: &Assignment<'_>) -> Result<Box<[u8]>, Error> {
    let mut value = field_storage(assignment.decoded_len)?;
    let mut bytes = assignment.encoded.iter().copied();
    while let Some(byte) = bytes.next() {
        // The line scan established both the escape and the decoded length.
        value.push(if byte == b'\\' {
            unescape(bytes.next().unwrap()).unwrap()
        } else {
            byte
        });
    }
    Ok(value.into_boxed_slice())
}

fn grow_entries(entries: &mut Vec<Entry>) -> Result<(), Error> {
    let capacity = entries.capacity();
    let limit = BYTE_LIMIT / size_of::<Entry>();
    let needed = capacity + 1;
    if needed > limit {
        return Err(Error::Runtime(ALLOCATION_FAILED));
    }
    let target = if capacity >= 2 && capacity <= limit / 2 {
        capacity * 2
    } else {
        needed
    };
    let mut fresh = Vec::new();
    if fresh.try_reserve_exact(target).is_err()
        && (target == needed || fresh.try_reserve_exact(needed).is_err())
    {
        return Err(Error::Runtime(ALLOCATION_FAILED));
    }
    fresh.append(entries);
    *entries = fresh;
    Ok(())
}

fn hash_step(mut hash: u64, bytes: &[u8]) -> u64 {
    for &byte in bytes {
        hash = (hash * 31 + u64::from(byte)) % HASH_MODULUS;
    }
    hash
}

fn make_composite(section: &[u8], key: &[u8]) -> Result<Box<[u8]>, Error> {
    let mut composite = field_storage(section.len() + 1 + key.len())?;
    composite.extend_from_slice(section);
    composite.push(0);
    composite.extend_from_slice(key);
    Ok(composite.into_boxed_slice())
}

fn grow_bucket(bucket: &mut Vec<Slot>) -> Result<(), Error> {
    let capacity = bucket.capacity();
    let limit = BYTE_LIMIT / size_of::<Slot>();
    let needed = capacity + 1;
    if needed > limit {
        return Err(Error::Runtime(ALLOCATION_FAILED));
    }
    let target = if capacity < 4 {
        4
    } else if capacity <= limit / 2 {
        capacity * 2
    } else {
        needed
    };
    let target = target.max(needed);
    let mut fresh = Vec::new();
    if fresh.try_reserve_exact(target).is_err()
        && (target == needed || fresh.try_reserve_exact(needed).is_err())
    {
        return Err(Error::Runtime(ALLOCATION_FAILED));
    }
    fresh.append(bucket);
    *bucket = fresh;
    Ok(())
}

// Non-fatal doubling: every fallible step precedes the first move.
fn rehash(index: &mut Index) {
    let n = index.active;
    let doubled = n * 2;
    let mut outer: Vec<Vec<Slot>> = Vec::new();
    let mut targets: Vec<Vec<Slot>> = Vec::new();
    if outer.try_reserve_exact(doubled).is_err() || targets.try_reserve_exact(n).is_err() {
        return;
    }
    for bucket in &index.buckets {
        let movers = bucket
            .iter()
            .filter(|slot| hash_step(7, &slot.composite) % doubled as u64 >= n as u64)
            .count();
        let mut target = Vec::new();
        if movers > 0 && target.try_reserve_exact(movers).is_err() {
            return;
        }
        targets.push(target);
    }
    outer.append(&mut index.buckets);
    for i in 0..n {
        let mut chain = std::mem::take(&mut outer[i]);
        let mut moved = std::mem::take(&mut targets[i]);
        let mut kept = 0;
        for j in 0..chain.len() {
            if hash_step(7, &chain[j].composite) % doubled as u64 >= n as u64 {
                let placeholder = Slot { composite: Box::default(), index: 0 };
                moved.push(std::mem::replace(&mut chain[j], placeholder));
            } else {
                chain.swap(kept, j);
                kept += 1;
            }
        }
        chain.truncate(kept);
        outer[i] = chain;
        targets[i] = moved;
    }
    outer.append(&mut targets);
    index.buckets = outer;
    index.active = doubled;
}

fn parse(input: &[u8]) -> Result<Vec<Entry>, Error> {
    if std::str::from_utf8(input).is_err() {
        return Err(Error::Config(Diagnostic {
            kind: "invalid-utf8",
            start: 0,
            end: input.len(),
        }));
    }
    let mut entries: Vec<Entry> = Vec::new();
    let mut index = Index { buckets: Vec::new(), active: INITIAL_BUCKETS, count: 0 };
    index
        .buckets
        .try_reserve_exact(INITIAL_BUCKETS)
        .map_err(|_| Error::Runtime(ALLOCATION_FAILED))?;
    index.buckets.resize_with(INITIAL_BUCKETS, Vec::new);
    let mut section: &[u8] = &[];
    let mut offset = 0;
    for raw in input.split_inclusive(|&byte| byte == b'\n') {
        let line = match raw.strip_suffix(b"\n") {
            Some(body) => body.strip_suffix(b"\r").unwrap_or(body),
            None => raw,
        };
        let scanned = scan_line(line, offset).map_err(Error::Config)?;
        offset += raw.len();
        let pair = match scanned {
            Line::Pair(pair) => pair,
            Line::Section(name) => {
                section = name;
                continue;
            }
            Line::Ignored => continue,
        };
        let temp = make_composite(section, pair.key)?;
        // Map.add validates the composite before hashing; it is valid by construction.
        if std::str::from_utf8(&temp).is_err() {
            std::process::abort();
        }
        let hash = hash_step(7, &temp);
        let chain = &index.buckets[(hash % index.active as u64) as usize];
        if chain.iter().any(|slot| *slot.composite == *temp) {
            return Err(Error::Config(Diagnostic {
                kind: "duplicate-key",
                start: pair.key_at,
                end: pair.key_at + pair.key.len(),
            }));
        }
        if index.count >= 2 * index.active && index.active < MAX_BUCKETS {
            rehash(&mut index);
        }
        let slot = (hash % index.active as u64) as usize;
        let stored = copy_field(&temp)?;
        if index.buckets[slot].len() == index.buckets[slot].capacity() {
            grow_bucket(&mut index.buckets[slot])?;
        }
        index.buckets[slot].push(Slot { composite: stored, index: entries.len() });
        index.count += 1;
        drop(temp);
        let entry = Entry {
            section: copy_field(section)?,
            key: copy_field(pair.key)?,
            value: decode_field(&pair)?,
        };
        if entries.len() == entries.capacity() {
            grow_entries(&mut entries)?;
        }
        entries.push(entry);
    }
    Ok(entries)
}

fn fold_field(mut digest: u32, bytes: &[u8]) -> u32 {
    for &byte in bytes {
        digest = (digest * 257 + u32::from(byte)) % 65521;
    }
    (digest * 257) % 65521
}

fn summarize(entries: &[Entry]) -> Report {
    let mut report = Report {
        entries: entries.len(),
        section_bytes: 0,
        key_bytes: 0,
        value_bytes: 0,
        digest: 1,
    };
    for entry in entries {
        report.section_bytes += entry.section.len() as u64;
        report.key_bytes += entry.key.len() as u64;
        report.value_bytes += entry.value.len() as u64;
        report.digest = fold_field(report.digest, &entry.section);
        report.digest = fold_field(report.digest, &entry.key);
        report.digest = fold_field(report.digest, &entry.value);
    }
    report
}

fn run() -> Result<Report, Error> {
    let input = read_input().map_err(Error::Runtime)?;
    let entries = parse(&input)?;
    Ok(summarize(&entries))
}

fn main() -> ExitCode {
    let result = run();
    let mut output = io::stdout().lock();
    let written = match &result {
        Ok(report) => writeln!(
            output,
            "entries {} section-bytes {} key-bytes {} value-bytes {} digest {}",
            report.entries,
            report.section_bytes,
            report.key_bytes,
            report.value_bytes,
            report.digest,
        ),
        Err(Error::Config(diagnostic)) => writeln!(
            output,
            "error {} bytes {} {}",
            diagnostic.kind, diagnostic.start, diagnostic.end,
        ),
        Err(Error::Runtime(message)) => writeln!(output, "{message}"),
    };
    if written.and_then(|_| output.flush()).is_err() {
        let _ = writeln!(output, "output write failed");
        return ExitCode::FAILURE;
    }
    if result.is_ok() {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
