// Text-mode stdin benchmark for applications/config_check. Keep the original
// bytes for source locations and quoted keys, decoding keys for comparison.
use std::collections::HashSet;
use std::io::{self, Read, Write};
use std::process::ExitCode;

const INPUT_LIMIT: usize = 4 * 1024 * 1024;
const MAX_PROBLEMS: usize = 100;
const KEY_BYTES: usize = 256;
const EOF: &str = "unexpected end of input";
const SURROGATE: &str = "unpaired surrogate escape";

#[derive(Clone, Copy)]
enum Kind {
    Object(&'static [Field]),
    Text(usize),
    Whole(i64, i64),
    Flag,
    Tags,
}

#[derive(Clone, Copy)]
struct Field(&'static str, Kind, bool);

const ROOT: &[Field] = &[
    Field("name", Kind::Text(64), true),
    Field("port", Kind::Whole(1, 65535), true),
    Field("workers", Kind::Whole(1, 256), false),
    Field("debug", Kind::Flag, false),
    Field("tags", Kind::Tags, false),
    Field("limits", Kind::Object(LIMITS), true),
];
const LIMITS: &[Field] = &[
    Field("memory", Kind::Whole(1, 1048576), true),
    Field("timeout", Kind::Whole(0, 3600), false),
];

type Checked<T> = Result<T, (usize, &'static str)>;

struct Checker<'a> {
    data: &'a [u8],
    pos: usize,
    problems: Vec<(usize, String)>,
}

impl Checker<'_> {
    fn report(&mut self, at: usize, message: impl Into<String>) -> Checked<()> {
        if self.problems.len() == MAX_PROBLEMS {
            return Err((at, "too many problems, giving up"));
        }
        self.problems.push((at, message.into()));
        Ok(())
    }

    fn wrong(&mut self, at: usize, field: Option<Field>) -> Checked<()> {
        if let Some(Field(name, kind, _)) = field {
            let expected = match kind {
                Kind::Object(_) => "an object",
                Kind::Text(_) => "a string",
                Kind::Whole(..) => "an integer",
                Kind::Flag => "true or false",
                Kind::Tags => "a list of strings",
            };
            self.report(at, format!("{name} must be {expected}"))?;
        }
        Ok(())
    }

    fn space(&mut self) {
        while matches!(self.data.get(self.pos), Some(b' ' | b'\n' | b'\t' | b'\r')) {
            self.pos += 1;
        }
    }

    fn peek(&self) -> Checked<u8> {
        self.data.get(self.pos).copied().ok_or((self.pos, EOF))
    }

    fn eat(&mut self, byte: u8) -> bool {
        if self.data.get(self.pos) == Some(&byte) {
            self.pos += 1;
            true
        } else {
            false
        }
    }

    fn hex4(&mut self, slash: usize) -> Checked<u32> {
        let mut code = 0;
        for _ in 0..4 {
            let digit = char::from(self.peek()?)
                .to_digit(16)
                .ok_or((slash, "invalid \\u escape"))?;
            code = 16 * code + digit;
            self.pos += 1;
        }
        Ok(code)
    }

    fn escape(&mut self) -> Checked<char> {
        let slash = self.pos;
        self.pos += 1;
        let byte = self.peek()?;
        self.pos += 1;
        Ok(match byte {
            b'"' | b'\\' | b'/' => char::from(byte),
            b'b' => '\x08',
            b'f' => '\x0c',
            b'n' => '\n',
            b'r' => '\r',
            b't' => '\t',
            b'u' => {
                let high = self.hex4(slash)?;
                let code = if (0xd800..=0xdbff).contains(&high) {
                    let next = self.pos;
                    if !self.eat(b'\\') || !self.eat(b'u') {
                        return Err((slash, SURROGATE));
                    }
                    let low = self.hex4(next)?;
                    if !(0xdc00..=0xdfff).contains(&low) {
                        return Err((slash, SURROGATE));
                    }
                    0x10000 + ((high - 0xd800) << 10) + (low - 0xdc00)
                } else {
                    high
                };
                char::from_u32(code).ok_or((slash, SURROGATE))?
            }
            _ => return Err((slash, "invalid escape")),
        })
    }

    // Count Unicode scalars even when we only need the bounded key prefix.
    fn string(&mut self, mut key: Option<&mut String>) -> Checked<usize> {
        self.pos += 1;
        let mut length = 0;
        loop {
            let at = self.pos;
            let ch = match self.peek()? {
                b'"' => {
                    self.pos += 1;
                    return Ok(length);
                }
                0..=31 => return Err((at, "control character in string")),
                b'\\' => self.escape()?,
                byte @ 32..=127 => {
                    self.pos += 1;
                    char::from(byte)
                }
                byte => {
                    let width = match byte {
                        0xc2..=0xdf => 2,
                        0xe0..=0xef => 3,
                        0xf0..=0xf4 => 4,
                        _ => return Err((at, "invalid UTF-8")),
                    };
                    let ch = self
                        .data
                        .get(at..at + width)
                        .and_then(|bytes| std::str::from_utf8(bytes).ok())
                        .and_then(|text| text.chars().next())
                        .ok_or((at, "invalid UTF-8"))?;
                    self.pos += width;
                    ch
                }
            };
            if let Some(out) = &mut key {
                if out.len() <= KEY_BYTES {
                    out.push(ch);
                }
            }
            length += 1;
        }
    }

    fn digits(&mut self) -> Checked<()> {
        if !self.peek()?.is_ascii_digit() {
            return Err((self.pos, "invalid number"));
        }
        while matches!(self.data.get(self.pos), Some(b'0'..=b'9')) {
            self.pos += 1;
        }
        Ok(())
    }

    // None means syntactically valid but fractional or exponential. A huge
    // integer is still an integer and must produce a range diagnostic.
    fn number(&mut self) -> Checked<Option<i64>> {
        let negative = self.eat(b'-');
        let start = self.pos;
        if !self.eat(b'0') {
            self.digits()?;
        }
        let integer = &self.data[start..self.pos];
        let fraction = self.eat(b'.');
        if fraction {
            self.digits()?;
        }
        if self.eat(b'e') || self.eat(b'E') {
            if !self.eat(b'+') {
                self.eat(b'-');
            }
            self.digits()?;
            return Ok(None);
        }
        if fraction {
            return Ok(None);
        }
        let mut n = 0i64;
        for &digit in integer {
            n = n.saturating_mul(10).saturating_add(i64::from(digit - b'0'));
        }
        Ok(Some(if negative { -n } else { n }))
    }

    fn word(&mut self, token: &[u8]) -> Checked<()> {
        for &byte in token {
            if self.peek()? != byte {
                return Err((self.pos, "unexpected character"));
            }
            self.pos += 1;
        }
        Ok(())
    }

    fn value(&mut self, field: Option<Field>, depth: usize) -> Checked<()> {
        self.space();
        let at = self.pos;
        match self.peek()? {
            b'{' => {
                let fields: &[Field] = if let Some(Field(_, Kind::Object(fields), _)) = field {
                    fields
                } else {
                    self.wrong(at, field)?;
                    &[]
                };
                self.object(fields, depth + 1)
            }
            b'[' => self.array(field, depth + 1),
            b'"' => {
                let length = self.string(None)?;
                if let Some(Field(name, Kind::Text(max), _)) = field {
                    if !(1..=max).contains(&length) {
                        self.report(at, format!("{name} must have 1 to {max} characters"))?;
                    }
                    Ok(())
                } else {
                    self.wrong(at, field)
                }
            }
            b'-' | b'0'..=b'9' => {
                let number = self.number()?;
                if let (Some(Field(name, Kind::Whole(low, high), _)), Some(n)) = (field, number) {
                    if !(low..=high).contains(&n) {
                        self.report(at, format!("{name} must be between {low} and {high}"))?;
                    }
                    Ok(())
                } else {
                    self.wrong(at, field)
                }
            }
            byte @ (b't' | b'f') => {
                self.word(if byte == b't' { b"true" } else { b"false" })?;
                if matches!(field, Some(Field(_, Kind::Flag, _))) {
                    Ok(())
                } else {
                    self.wrong(at, field)
                }
            }
            b'n' => {
                self.word(b"null")?;
                self.wrong(at, field)
            }
            _ => Err((at, "unexpected character")),
        }
    }

    fn enter(&mut self, depth: usize) -> Checked<()> {
        if depth > 16 {
            return Err((self.pos, "nesting is deeper than 16 levels"));
        }
        self.pos += 1;
        self.space();
        Ok(())
    }

    fn array(&mut self, field: Option<Field>, depth: usize) -> Checked<()> {
        let at = self.pos;
        self.enter(depth)?;
        let item = if matches!(field, Some(Field(_, Kind::Tags, _))) {
            Some(Field("tag", Kind::Text(32), true))
        } else {
            self.wrong(at, field)?;
            None
        };
        if self.eat(b']') {
            return Ok(());
        }
        let mut count = 0;
        loop {
            if item.is_some() && count == 8 {
                self.report(self.pos, "tags may have at most 8 items")?;
            }
            self.value(item, depth)?;
            count += 1;
            self.space();
            match self.peek()? {
                b']' => {
                    self.pos += 1;
                    return Ok(());
                }
                b',' => self.pos += 1,
                _ => return Err((self.pos, "expected ',' or ']'")),
            }
            self.space();
        }
    }

    fn key_problem(&mut self, at: usize, why: &str) -> Checked<()> {
        let raw = &self.data[at..self.pos];
        if raw.len() <= 40 && raw.is_ascii() {
            self.report(at, format!("{why} {}", std::str::from_utf8(raw).unwrap()))
        } else {
            self.report(at, why)
        }
    }

    fn object(&mut self, fields: &[Field], depth: usize) -> Checked<()> {
        self.enter(depth)?;
        let mut seen = HashSet::new();
        if self.peek()? != b'}' {
            loop {
                let at = self.pos;
                if self.peek()? != b'"' {
                    return Err((at, "expected a string key"));
                }
                let mut key = String::new();
                self.string(Some(&mut key))?;
                let mut spec = None;
                if key.len() > KEY_BYTES {
                    self.report(at, "key is longer than 256 bytes")?;
                } else if seen.contains(&key) {
                    self.key_problem(at, "duplicate field")?;
                } else {
                    spec = fields.iter().copied().find(|f| f.0 == key.as_str());
                    if spec.is_none() {
                        self.key_problem(at, "unknown field")?;
                    }
                    seen.insert(key);
                }
                self.space();
                if self.peek()? != b':' {
                    return Err((self.pos, "expected ':' after the key"));
                }
                self.pos += 1;
                self.value(spec, depth)?;
                self.space();
                match self.peek()? {
                    b'}' => break,
                    b',' => self.pos += 1,
                    _ => return Err((self.pos, "expected ',' or '}'")),
                }
                self.space();
            }
        }
        for &Field(name, _, required) in fields {
            if required && !seen.contains(name) {
                self.report(self.pos, format!("missing required field \"{name}\""))?;
            }
        }
        self.pos += 1;
        Ok(())
    }

    fn check(&mut self) -> Checked<()> {
        self.value(Some(Field("document", Kind::Object(ROOT), true)), 0)?;
        self.space();
        if self.pos < self.data.len() {
            return Err((self.pos, "unexpected content after the document"));
        }
        Ok(())
    }

    fn write(&self, mut out: impl Write) -> io::Result<()> {
        // Reports are in source order. Count each UTF-8 lead byte once.
        let (mut line, mut column, mut pos) = (1, 1, 0);
        for (at, message) in &self.problems {
            for &byte in &self.data[pos..*at] {
                if byte == b'\n' {
                    line += 1;
                    column = 1;
                } else if byte & 0xc0 != 0x80 {
                    column += 1;
                }
            }
            pos = *at;
            writeln!(out, "{line}:{column}: {message}")?;
        }
        out.flush()
    }
}

fn run() -> Result<ExitCode, &'static str> {
    let mut input = Vec::new();
    let mut chunk = [0; 65536];
    let mut stdin = io::stdin().lock();
    loop {
        let got = stdin.read(&mut chunk).map_err(|_| "input read failed")?;
        if got == 0 {
            break;
        }
        if input.len() + got > INPUT_LIMIT {
            return Err("input is larger than 4 MiB");
        }
        input.extend_from_slice(&chunk[..got]);
    }
    let mut checker = Checker {
        data: &input,
        pos: 0,
        problems: Vec::new(),
    };
    if let Err((at, why)) = checker.check() {
        checker.problems.push((at, why.to_owned()));
    }
    checker
        .write(io::stdout().lock())
        .map_err(|_| "output write failed")?;
    Ok(if checker.problems.is_empty() {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    })
}

fn main() -> ExitCode {
    match run() {
        Ok(code) => code,
        Err(message) => {
            eprintln!("config_check: {message}");
            ExitCode::from(2)
        }
    }
}
