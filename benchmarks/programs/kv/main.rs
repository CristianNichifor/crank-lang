// Native KV port. Scan through a bounded window, retain only keys and record
// offsets, and read values from the pending append buffer or the open file.
use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

const MAGIC: &[u8] = b"crank-kv 1\n";
const HEADER: usize = 16;
const LONGEST_KEY: usize = 255;
const LONGEST_VALUE: usize = 1048576;
const LARGEST: usize = 64 * 1024 * 1024;
const DELETED: u32 = 1 << 31;
const WINDOW: usize = 1179648;
const BUFFER: usize = 65536;

const USAGE: &str = "usage: kv FILE get KEY | set KEY VALUE | delete KEY | list | compact | batch";
const BAD_LINE: &str = "a line is: get KEY, set KEY VALUE or delete KEY";
const BAD_KEY: &str = "a key is 1 to 255 bytes of UTF-8 without spaces and control characters";
const TOO_LONG: &str = "a value is at most 1048576 bytes";
const DAMAGED: &str = "the store is damaged; nothing was changed";
const FULL: &str = "a store has at most 64 MiB; compact it or delete some keys";
const LOCKED: &str = "another kv is writing to this store, or one was stopped; delete the .lock file if none is running";
const MISSING: &str = "no such key";
const STOPPED: &str = "the batch stopped there; what came before that line is kept";
const NOT_FOUND: &str = "no such file or directory";
const NO_MEMORY: &str = "allocation failed";
const OPEN_FAILED: &str = "file open failed";
const READ_FAILED: &str = "input read failed";
const WRITE_FAILED: &str = "file write failed";
const SYNC_FAILED: &str = "file sync failed";
const INVALID: &str = "invalid path segment";
const ESCAPES: &str = "path escapes directory";
const LINK: &str = "path crosses a symbolic link";
type Result<T> = std::result::Result<T, &'static str>;

fn cause(error: io::Error, otherwise: &'static str) -> &'static str {
    match error.kind() {
        io::ErrorKind::NotFound => NOT_FOUND,
        io::ErrorKind::AlreadyExists => "file already exists",
        io::ErrorKind::PermissionDenied => "permission denied",
        #[cfg(unix)]
        _ if error.raw_os_error() == Some(20) => "path is not a directory",
        #[cfg(unix)]
        _ if error.raw_os_error() == Some(21) => "path is a directory",
        #[cfg(unix)]
        _ if error.raw_os_error() == Some(30) => "permission denied",
        _ => otherwise,
    }
}

fn check_path(name: &str) -> Result<()> {
    if name.starts_with('/') {
        return Err(ESCAPES);
    }
    let mut path = PathBuf::new();
    for part in name.split('/') {
        if part == ".." {
            return Err(ESCAPES);
        }
        if part.is_empty() || part == "." || part.bytes().any(|b| matches!(b, 0..=31 | 127 | b'\\' | b':')) {
            return Err(INVALID);
        }
        path.push(part);
        if path.is_symlink() {
            return Err(LINK);
        }
    }
    Ok(())
}

#[derive(Clone, Copy)]
enum Command<'a> {
    Get(&'a [u8]),
    Set(&'a [u8], &'a [u8]),
    Delete(&'a [u8]),
    List,
    Compact,
    Batch,
}

fn key(data: &[u8]) -> Result<&[u8]> {
    if data.is_empty() || data.len() > LONGEST_KEY || data.iter().any(|&b| b <= 32 || b == 127)
        || std::str::from_utf8(data).is_err()
    {
        return Err(BAD_KEY);
    }
    Ok(data)
}

fn set<'a>(name: &'a [u8], value: &'a [u8]) -> Result<Command<'a>> {
    let name = key(name)?;
    if value.len() > LONGEST_VALUE {
        return Err(TOO_LONG);
    }
    Ok(Command::Set(name, value))
}

fn command<'a>(args: &[&'a [u8]]) -> Result<Command<'a>> {
    match args {
        [verb] if *verb == b"list" => Ok(Command::List),
        [verb] if *verb == b"compact" => Ok(Command::Compact),
        [verb] if *verb == b"batch" => Ok(Command::Batch),
        [verb, name] if *verb == b"get" => Ok(Command::Get(key(*name)?)),
        [verb, name] if *verb == b"delete" => Ok(Command::Delete(key(*name)?)),
        [verb, name, value] if *verb == b"set" => set(*name, *value),
        _ => Err(USAGE),
    }
}

fn parse(line: &[u8]) -> Result<Command<'_>> {
    if let Some(name) = line.strip_prefix(b"get ") {
        return Ok(Command::Get(key(name)?));
    }
    if let Some(name) = line.strip_prefix(b"delete ") {
        return Ok(Command::Delete(key(name)?));
    }
    let rest = line.strip_prefix(b"set ").ok_or(BAD_LINE)?;
    let split = rest.iter().position(|&b| b == b' ').ok_or(BAD_LINE)?;
    set(&rest[..split], &rest[split + 1..])
}

// CRC-32, slicing by eight as in the C port.
type Rows = [[u32; 256]; 8];

fn tables() -> Rows {
    let mut rows = [[0; 256]; 8];
    for i in 0..256 {
        let mut v = i as u32;
        for _ in 0..8 {
            v = (v >> 1) ^ if v & 1 == 1 { 0xedb88320 } else { 0 };
        }
        rows[0][i] = v;
    }
    for n in 1..8 {
        for i in 0..256 {
            let v = rows[n - 1][i];
            rows[n][i] = (v >> 8) ^ rows[0][v as u8 as usize];
        }
    }
    rows
}

fn checksum(rows: &Rows, data: &[u8]) -> u32 {
    let mut sum = u32::MAX;
    let mut chunks = data.chunks_exact(8);
    for chunk in &mut chunks {
        let word = u64::from_le_bytes(chunk.try_into().unwrap()) ^ u64::from(sum);
        let b = word.to_le_bytes();
        sum = rows[7][b[0] as usize] ^ rows[6][b[1] as usize]
            ^ rows[5][b[2] as usize] ^ rows[4][b[3] as usize]
            ^ rows[3][b[4] as usize] ^ rows[2][b[5] as usize]
            ^ rows[1][b[6] as usize] ^ rows[0][b[7] as usize];
    }
    for &byte in chunks.remainder() {
        sum = (sum >> 8) ^ rows[0][(sum as u8 ^ byte) as usize];
    }
    !sum
}

fn word(bytes: &[u8]) -> u32 {
    u32::from_le_bytes(bytes[..4].try_into().unwrap())
}

struct Window {
    room: Vec<u8>,
    start: usize,
    end: usize,
}

impl Window {
    fn reach(&mut self, file: &mut File, need: usize) -> Result<bool> {
        while self.end - self.start < need {
            if WINDOW - self.start < need {
                self.room.copy_within(self.start..self.end, 0);
                self.end -= self.start;
                self.start = 0;
            }
            match file.read(&mut self.room[self.end..]) {
                Ok(0) => return Ok(false),
                Ok(count) => self.end += count,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(_) => return Err(READ_FAILED),
            }
        }
        Ok(true)
    }

    fn zero_tail(&mut self, file: &mut File) -> Result<bool> {
        while self.reach(file, 1)? {
            if self.room[self.start..self.end].iter().any(|&b| b != 0) {
                return Ok(false);
            }
            self.start = self.end;
        }
        Ok(true)
    }
}

#[derive(Clone, Copy)]
struct Place {
    offset: usize,
    len: usize,
}

struct Store {
    entries: HashMap<Vec<u8>, Place>,
    whole: usize,
    pending: Vec<u8>,
    unfinished: bool,
}

impl Store {
    fn index(&mut self, name: &[u8], offset: usize, len: usize, deleted: bool) {
        if deleted {
            self.entries.remove(name);
        } else if let Some(place) = self.entries.get_mut(name) {
            *place = Place { offset, len };
        } else {
            self.entries.insert(name.to_vec(), Place { offset, len });
        }
    }

    fn scan(file: &mut File, rows: &Rows) -> Result<Self> {
        let mut window = Window { room: vec![0; WINDOW], start: 0, end: 0 };
        if !window.reach(file, MAGIC.len())? || &window.room[..MAGIC.len()] != MAGIC {
            return Err("this file is not a store");
        }
        window.start = MAGIC.len();
        let mut store = Store {
            entries: HashMap::with_capacity(128),
            whole: MAGIC.len(),
            pending: Vec::new(),
            unfinished: false,
        };
        loop {
            if !window.reach(file, HEADER)? {
                store.unfinished = window.end > window.start;
                break;
            }
            let head = &window.room[window.start..window.start + HEADER];
            let flags = word(&head[4..]);
            let name_len = (flags & !DELETED) as usize;
            let len = word(&head[8..]) as usize;
            let expected = word(&head[12..]);
            if checksum(rows, &head[4..]) != word(head)
                || !(1..=LONGEST_KEY).contains(&name_len) || len > LONGEST_VALUE
            {
                if !window.zero_tail(file)? {
                    return Err(DAMAGED);
                }
                store.unfinished = true;
                break;
            }
            let size = HEADER + name_len + len;
            if !window.reach(file, size)? {
                store.unfinished = true;
                break;
            }
            let body = &window.room[window.start + HEADER..window.start + size];
            if checksum(rows, body) != expected {
                return Err(DAMAGED);
            }
            store.index(&body[..name_len], store.whole, len, flags & DELETED != 0);
            store.whole += size;
            window.start += size;
        }
        Ok(store)
    }

    fn sorted(&self) -> Vec<(&[u8], Place)> {
        let mut keys: Vec<_> = self.entries.iter().map(|(k, &v)| (k.as_slice(), v)).collect();
        keys.sort_unstable_by(|a, b| a.0.cmp(b.0));
        keys
    }

    fn compact(&self, file: &File) -> Result<Vec<u8>> {
        let keys = self.sorted();
        let size = keys.iter().fold(MAGIC.len(), |n, (key, p)| n + HEADER + key.len() + p.len);
        let mut image = Vec::new();
        image.try_reserve_exact(size).map_err(|_| NO_MEMORY)?;
        image.extend_from_slice(MAGIC);
        for (name, place) in keys {
            read_at(file, place.offset, HEADER + name.len() + place.len, &mut image)?;
        }
        Ok(image)
    }

    fn get(&self, file: &File, name: &[u8], out: &mut Vec<u8>) -> Result<()> {
        let place = self.entries.get(name).ok_or(MISSING)?;
        let at = place.offset + HEADER + name.len();
        if place.offset < self.whole {
            read_at(file, at, place.len, out)?;
        } else {
            let start = at - self.whole;
            out.extend_from_slice(&self.pending[start..start + place.len]);
        }
        out.push(b'\n');
        Ok(())
    }

    fn flush(&mut self, end: &mut File) -> Result<()> {
        if !self.pending.is_empty() {
            // Never retry the same bytes after a partial append.
            end.write_all(&self.pending).map_err(|_| WRITE_FAILED)?;
            self.whole += self.pending.len();
            self.pending = Vec::with_capacity(BUFFER * 2);
        }
        Ok(())
    }

    fn finish(&mut self, end: &mut File) -> Result<()> {
        self.flush(end)?;
        end.sync_all().map_err(|_| SYNC_FAILED)
    }

    fn append(&mut self, end: &mut File, rows: &Rows, name: &[u8], value: Option<&[u8]>) -> Result<()> {
        let deleted = value.is_none();
        let value = value.unwrap_or_default();
        let offset = self.whole + self.pending.len();
        let size = HEADER + name.len() + value.len();
        if offset + size > LARGEST {
            return Err(FULL);
        }
        let start = self.pending.len();
        self.pending.try_reserve(size).map_err(|_| NO_MEMORY)?;
        self.pending.resize(start + HEADER, 0);
        self.pending.extend_from_slice(name);
        self.pending.extend_from_slice(value);
        let record = &mut self.pending[start..];
        let flags = name.len() as u32 | if deleted { DELETED } else { 0 };
        let body_crc = checksum(rows, &record[HEADER..]);
        record[4..8].copy_from_slice(&flags.to_le_bytes());
        record[8..12].copy_from_slice(&(value.len() as u32).to_le_bytes());
        record[12..16].copy_from_slice(&body_crc.to_le_bytes());
        let header_crc = checksum(rows, &record[4..16]);
        record[0..4].copy_from_slice(&header_crc.to_le_bytes());
        self.index(name, offset, value.len(), deleted);
        if self.pending.len() >= BUFFER {
            self.flush(end)?;
        }
        Ok(())
    }
}

fn read_at(file: &File, offset: usize, len: usize, out: &mut Vec<u8>) -> Result<()> {
    let start = out.len();
    out.try_reserve(len).map_err(|_| NO_MEMORY)?;
    out.resize(start + len, 0);
    let mut done = 0;
    while done < len {
        let buf = &mut out[start + done..];
        let at = (offset + done) as u64;
        #[cfg(unix)]
        let result = std::os::unix::fs::FileExt::read_at(file, buf, at);
        #[cfg(windows)]
        let result = std::os::windows::fs::FileExt::seek_read(file, buf, at);
        match result {
            Ok(n) if n > 0 => done += n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            _ => {
                out.truncate(start);
                return Err(READ_FAILED);
            }
        }
    }
    Ok(())
}

// This guard owns only a name that this process created exclusively.
struct RemoveOnDrop(Option<PathBuf>);

impl Drop for RemoveOnDrop {
    fn drop(&mut self) {
        if let Some(path) = self.0.take() {
            let _ = fs::remove_file(path);
        }
    }
}

fn lock(name: &str) -> Result<RemoveOnDrop> {
    let path = PathBuf::from(format!("{name}.lock"));
    match OpenOptions::new().write(true).create_new(true).open(&path) {
        Ok(_) => Ok(RemoveOnDrop(Some(path))),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Err(LOCKED),
        Err(e) => Err(cause(e, OPEN_FAILED)),
    }
}

// Commit a complete image with a sibling rename. Never overwrite another
// process's temporary file, and retain the mode of an existing store.
fn replace(path: &Path, image: &[u8]) -> Result<()> {
    let parent = path.parent().filter(|p| !p.as_os_str().is_empty()).unwrap_or(Path::new("."));
    #[cfg(unix)]
    let old = match path.metadata() {
        Ok(metadata) => Some(metadata.permissions()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => None,
        Err(e) => return Err(cause(e, OPEN_FAILED)),
    };
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    if let Some(mode) = &old {
        use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
        options.mode(mode.mode() & 0o7777);
    }

    for serial in 0..=u32::MAX {
        let spare = parent.join(format!(".crank-{serial:08x}.tmp"));
        let mut file = match options.open(&spare) {
            Ok(f) => f,
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(cause(e, OPEN_FAILED)),
        };
        let mut guard = RemoveOnDrop(Some(spare));
        #[cfg(unix)]
        if let Some(mode) = &old {
            file.set_permissions(mode.clone()).map_err(|e| cause(e, OPEN_FAILED))?;
        }
        file.write_all(image).map_err(|_| WRITE_FAILED)?;
        file.sync_all().map_err(|_| SYNC_FAILED)?;
        drop(file);
        fs::rename(guard.0.as_ref().unwrap(), path).map_err(|e| cause(e, "rename failed"))?;
        // The temporary path is no longer ours once the rename succeeds.
        guard.0 = None;
        #[cfg(unix)]
        if let Ok(directory) = File::open(parent) {
            directory.sync_all().map_err(|_| SYNC_FAILED)?;
        }
        return Ok(());
    }
    Err(OPEN_FAILED)
}

fn flush(out: &mut Vec<u8>) -> Result<()> {
    if !out.is_empty() {
        io::stdout().lock().write_all(out).map_err(|_| WRITE_FAILED)?;
        out.clear();
    }
    Ok(())
}

fn append_file(path: &Path) -> Result<File> {
    OpenOptions::new().append(true).create(true).open(path).map_err(|e| cause(e, OPEN_FAILED))
}

fn batch(path: &Path, store: &mut Store, reader: &File, rows: &Rows) -> Result<bool> {
    let mut input = Vec::with_capacity(BUFFER);
    io::stdin().lock().read_to_end(&mut input).map_err(|e| {
        if e.kind() == io::ErrorKind::OutOfMemory { NO_MEMORY } else { READ_FAILED }
    })?;
    let mut end = append_file(path)?;
    let mut out = Vec::with_capacity(BUFFER);
    let mut missing = false;
    for (i, line) in input.split_inclusive(|&b| b == b'\n').enumerate() {
        let line = line.strip_suffix(b"\n").unwrap_or(line);
        let result = match parse(line) {
            Ok(Command::Get(name)) => store.get(reader, name, &mut out),
            Ok(Command::Set(name, value)) => store.append(&mut end, rows, name, Some(value)),
            Ok(Command::Delete(name)) if store.entries.contains_key(name) => {
                store.append(&mut end, rows, name, None)
            }
            Ok(Command::Delete(_)) => Err(MISSING),
            Ok(_) => unreachable!(),
            Err(why) => Err(why),
        };
        match result {
            Ok(()) => {}
            Err(MISSING) => {
                missing = true;
                eprintln!("kv: line {}: {MISSING}", i + 1);
            }
            Err(WRITE_FAILED) => return Err(WRITE_FAILED),
            Err(why) => {
                store.finish(&mut end)?;
                flush(&mut out)?;
                eprintln!("kv: line {}: {why}", i + 1);
                return Err(STOPPED);
            }
        }
        if out.len() >= BUFFER {
            flush(&mut out)?;
        }
    }
    store.finish(&mut end)?;
    flush(&mut out)?;
    Ok(missing)
}

fn run() -> Result<bool> {
    let words: Vec<_> = std::env::args_os().skip(1).collect();
    let args: Vec<_> = words.iter().map(|word| word.as_encoded_bytes()).collect();
    let (path, rest) = args.split_first().ok_or(USAGE)?;
    let verb = command(rest)?;
    let name = std::str::from_utf8(path).map_err(|_| INVALID)?;
    check_path(name)?;
    let path = Path::new(name);
    let rows = tables();
    let reading = matches!(verb, Command::Get(_) | Command::List);
    let _lock = if reading { None } else { Some(lock(name)?) };

    // The writer keeps the lock during creation, repair and every reopen.
    loop {
        let mut reader = match File::open(path) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound
                && matches!(verb, Command::Set(..) | Command::Batch) =>
            {
                replace(path, MAGIC)?;
                continue;
            }
            Err(e) => return Err(cause(e, OPEN_FAILED)),
        };
        let mut store = Store::scan(&mut reader, &rows)?;
        if store.unfinished && !reading {
            let mut image = Vec::new();
            read_at(&reader, 0, store.whole, &mut image)?;
            drop(reader);
            replace(path, &image)?;
            eprintln!("kv: dropped an unfinished write at the end of the store");
            continue;
        }
        match verb {
            Command::Get(key) => {
                let mut out = Vec::new();
                store.get(&reader, key, &mut out)?;
                flush(&mut out)?;
            }
            Command::List => {
                let mut out = Vec::with_capacity(BUFFER);
                for (key, _) in store.sorted() {
                    out.extend_from_slice(key);
                    out.push(b'\n');
                    if out.len() >= BUFFER {
                        flush(&mut out)?;
                    }
                }
                flush(&mut out)?;
            }
            Command::Compact => {
                let image = store.compact(&reader)?;
                drop(reader);
                replace(path, &image)?;
            }
            Command::Batch => return batch(path, &mut store, &reader, &rows),
            Command::Set(key, value) => {
                let mut end = append_file(path)?;
                store.append(&mut end, &rows, key, Some(value))?;
                store.finish(&mut end)?;
            }
            Command::Delete(key) => {
                if !store.entries.contains_key(key) {
                    return Err(MISSING);
                }
                let mut end = append_file(path)?;
                store.append(&mut end, &rows, key, None)?;
                store.finish(&mut end)?;
            }
        }
        return Ok(false);
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(missing) => ExitCode::from(u8::from(missing)),
        Err(message) => {
            eprintln!("kv: {message}");
            ExitCode::from(if message == MISSING { 1 } else { 2 })
        }
    }
}
