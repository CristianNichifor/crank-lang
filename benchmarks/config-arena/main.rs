use std::io::{self, Read, Write};
use std::mem::size_of;
use std::process::ExitCode;

const BYTE_LIMIT: usize = 64 * 1024 * 1024;
const ALLOCATION_FAILED: &str = "allocation failed";
const MAX_BUCKETS: usize = 1 << 20;
const INITIAL_BUCKETS: usize = 8;
const HASH_MODULUS: u64 = 1_000_000_007;

// Custom bounded bump baseline, not the bumpalo crate. Parser payloads and
// typed collection slabs share one aligned region; stdin remains host-owned.
struct Bump { data: *mut u8, used: usize, live: usize }
static mut BUMP: *mut Bump = std::ptr::null_mut();
impl Bump {
    fn new() -> Result<Self, Error> {
        let layout = std::alloc::Layout::from_size_align(BYTE_LIMIT, 16).unwrap();
        let data = unsafe { std::alloc::alloc(layout) };
        if data.is_null() { return Err(Error::Runtime(ALLOCATION_FAILED)); }
        Ok(Self {data, used: 0, live: 0})
    }
}
impl Drop for Bump {
    fn drop(&mut self) {
        assert_eq!(self.live, 0);
        unsafe { std::alloc::dealloc(self.data, std::alloc::Layout::from_size_align(BYTE_LIMIT,16).unwrap()); }
    }
}
fn carve(bytes: usize) -> Result<*mut u8, Error> {
    unsafe {
        let a = &mut *BUMP;
        let rounded = bytes.checked_add(15).ok_or(Error::Runtime(ALLOCATION_FAILED))? & !15;
        let charged = rounded.checked_add(16).ok_or(Error::Runtime(ALLOCATION_FAILED))?;
        if charged > BYTE_LIMIT - a.used { return Err(Error::Runtime(ALLOCATION_FAILED)); }
        let header = a.data.add(a.used);
        header.cast::<u64>().write(1);
        header.add(8).cast::<u64>().write(bytes as u64);
        a.used += charged;
        a.live += 1;
        Ok(header.add(16))
    }
}
unsafe fn release_carve(data: *mut u8) {
    if data.is_null() { return; }
    let a = &mut *BUMP;
    let marker = data.sub(16).cast::<u64>();
    assert_eq!(marker.read(), 1);
    assert!(a.live > 0);
    marker.write(0);
    a.live -= 1;
}
struct ArenaVec<T> { data: *mut T, len: usize, capacity: usize }
impl<T> ArenaVec<T> {
    fn with_capacity(capacity: usize) -> Result<Self, Error> {
        assert!(std::mem::align_of::<T>() <= 16 && size_of::<T>() != 0);
        let bytes = capacity.checked_mul(size_of::<T>()).ok_or(Error::Runtime(ALLOCATION_FAILED))?;
        Ok(Self {data: carve(bytes)?.cast(),len:0,capacity})
    }
    fn len(&self) -> usize { self.len }
    fn capacity(&self) -> usize { self.capacity }
    fn push(&mut self, value: T) {
        assert!(self.len < self.capacity);
        unsafe {self.data.add(self.len).write(value);}
        self.len += 1;
    }
    fn pop(&mut self) -> Option<T> {
        if self.len == 0 {return None;}
        self.len -= 1;
        Some(unsafe {self.data.add(self.len).read()})
    }
    fn append(&mut self, source: &mut Self) {
        assert!(source.len <= self.capacity - self.len);
        unsafe {std::ptr::copy_nonoverlapping(source.data,self.data.add(self.len),source.len);}
        self.len += source.len;
        source.len = 0;
    }
    fn reserve_to(&mut self, capacity: usize) -> Result<(), Error> {
        if capacity <= self.capacity {return Ok(());}
        let mut fresh = Self::with_capacity(capacity)?;
        fresh.append(self);
        *self = fresh;
        Ok(())
    }
}
impl ArenaVec<u8> {
    fn extend_from_slice(&mut self, source: &[u8]) {
        assert!(source.len() <= self.capacity - self.len);
        unsafe {std::ptr::copy_nonoverlapping(source.as_ptr(),self.data.add(self.len),source.len());}
        self.len += source.len();
    }
}
impl<T> std::ops::Deref for ArenaVec<T> {
    type Target = [T];
    fn deref(&self) -> &[T] {unsafe {std::slice::from_raw_parts(self.data,self.len)}}
}
impl<T> std::ops::DerefMut for ArenaVec<T> {
    fn deref_mut(&mut self) -> &mut [T] {unsafe {std::slice::from_raw_parts_mut(self.data,self.len)}}
}
impl<'a,T> IntoIterator for &'a ArenaVec<T> {
    type Item=&'a T;
    type IntoIter=std::slice::Iter<'a,T>;
    fn into_iter(self)->Self::IntoIter {self.iter()}
}
impl<T> Drop for ArenaVec<T> {
    fn drop(&mut self) {
        unsafe {
            std::ptr::drop_in_place(std::ptr::slice_from_raw_parts_mut(self.data,self.len));
            release_carve(self.data.cast());
        }
    }
}

struct Entry {
    section: ArenaVec<u8>,
    key: ArenaVec<u8>,
    value: ArenaVec<u8>,
}

// Chain element: the owned composite key (section, NUL, key) and the source index.
struct Slot {
    composite: ArenaVec<u8>,
    #[allow(dead_code)]
    index: usize,
}

struct Index {
    buckets: ArenaVec<ArenaVec<Slot>>,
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

fn field_storage(len: usize) -> Result<ArenaVec<u8>, Error> { ArenaVec::with_capacity(len) }

fn copy_field(source: &[u8]) -> Result<ArenaVec<u8>, Error> {
    let mut field = field_storage(source.len())?;
    field.extend_from_slice(source);
    Ok(field)
}

fn decode_field(assignment: &Assignment<'_>) -> Result<ArenaVec<u8>, Error> {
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
    Ok(value)
}

fn grow_entries(entries: &mut ArenaVec<Entry>) -> Result<(), Error> {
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
    if entries.reserve_to(target).is_err() {
        if target == needed { return Err(Error::Runtime(ALLOCATION_FAILED)); }
        entries.reserve_to(needed)?;
    }
    Ok(())
}

fn hash_step(mut hash: u64, bytes: &[u8]) -> u64 {
    for &byte in bytes {
        hash = (hash * 31 + u64::from(byte)) % HASH_MODULUS;
    }
    hash
}

fn make_composite(section: &[u8], key: &[u8]) -> Result<ArenaVec<u8>, Error> {
    let mut composite = field_storage(section.len() + 1 + key.len())?;
    composite.extend_from_slice(section);
    composite.push(0);
    composite.extend_from_slice(key);
    Ok(composite)
}

fn grow_bucket(bucket: &mut ArenaVec<Slot>) -> Result<(), Error> {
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
    if bucket.reserve_to(target).is_err() {
        if target == needed { return Err(Error::Runtime(ALLOCATION_FAILED)); }
        bucket.reserve_to(needed)?;
    }
    Ok(())
}

// Same reserve/scratch/move phases as core.map; successful preparation carves
// remain charged when a later preparation fails.
fn rehash(index: &mut Index) {
    let n=index.active;
    let doubled=n*2;
    if index.buckets.len() < doubled {
        if index.buckets.reserve_to(doubled).is_err() {return;}
        while index.buckets.len() < doubled {
            let Ok(empty)=ArenaVec::with_capacity(0) else {return;};
            index.buckets.push(empty);
        }
    }
    let mut longest=0;
    for i in 0..n {
        let moving=index.buckets[i].iter().filter(|s|hash_step(7,&s.composite)%doubled as u64>=n as u64).count();
        if index.buckets[i+n].reserve_to(moving).is_err(){return;}
        longest=longest.max(index.buckets[i].len());
    }
    let Ok(mut scratch)=ArenaVec::with_capacity(longest) else {return;};
    for i in 0..n {
        while let Some(item)=index.buckets[i].pop(){scratch.push(item);}
        while let Some(item)=scratch.pop(){
            let target=(hash_step(7,&item.composite)%doubled as u64) as usize;
            index.buckets[target].push(item);
        }
    }
    index.active=doubled;
}

// Upper bound on Pair lines, as core.config_arena's pair_candidates counts them.
fn pair_candidates(input: &[u8]) -> usize {
    let mut count = 0;
    let mut at_line_start = true;
    for &byte in input {
        if at_line_start && (name_start(byte) || byte == b' ' || byte == b'\t') {
            count += 1;
        }
        at_line_start = byte == b'\n' || byte == b'\r';
    }
    count
}

// Unified's pre-sized request (half the candidates, 8..2^20), rounded up to a
// power of two as Map.new_in does.
fn index_buckets(pairs: usize) -> usize {
    (pairs / 2 + pairs % 2).clamp(INITIAL_BUCKETS, MAX_BUCKETS).next_power_of_two()
}

// Map.new_in: on failure the partial index drops, releasing its carves.
fn new_index(size: usize) -> Result<Index, Error> {
    let mut index=Index{buckets:ArenaVec::with_capacity(size)?,active:size,count:0};
    for _ in 0..size {index.buckets.push(ArenaVec::with_capacity(0)?);}
    Ok(index)
}

fn parse(input: &[u8]) -> Result<ArenaVec<Entry>, Error> {
    if std::str::from_utf8(input).is_err() {
        return Err(Error::Config(Diagnostic {
            kind: "invalid-utf8",
            start: 0,
            end: input.len(),
        }));
    }
    let mut entries=ArenaVec::with_capacity(0)?;
    // Pre-sized so parsing does not rehash; falls back to eight buckets.
    let mut index=match new_index(index_buckets(pair_candidates(input))) {
        Ok(index) => index,
        Err(_) => new_index(INITIAL_BUCKETS)?,
    };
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
        let slot = (hash_step(7,&temp) % index.active as u64) as usize;
        let stored = copy_field(&temp)?;
        if std::str::from_utf8(&stored).is_err(){std::process::abort();}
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
    let mut arena=Bump::new()?;
    unsafe {BUMP=&mut arena;}
    let result=(||{let entries=parse(&input)?;Ok(summarize(&entries))})();
    assert_eq!(arena.live,0);
    unsafe {BUMP=std::ptr::null_mut();}
    drop(arena);
    result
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
