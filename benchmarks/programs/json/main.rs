use std::io::{self, Read};
use std::process::ExitCode;

const INPUT_LIMIT: usize = 64 * 1024 * 1024;

fn read_input() -> Option<Vec<u8>> {
    let mut data = Vec::new();
    io::stdin().lock().take(INPUT_LIMIT as u64 + 1).read_to_end(&mut data).ok()?;
    (data.len() <= INPUT_LIMIT).then_some(data)
}

/// Recursive descent over the input bytes; `None` marks invalid input.
#[derive(Default)]
struct Stats<'a> {
    data: &'a [u8],
    pos: usize,
    objects: u64,
    arrays: u64,
    strings: u64,
    chars: u64,
    numbers: u64,
    sum: i64,
    literals: u64,
    depth: u64,
}

fn space(byte: u8) -> bool {
    matches!(byte, b' ' | b'\n' | b'\t' | b'\r')
}

impl Stats<'_> {
    fn peek(&self) -> Option<u8> {
        self.data.get(self.pos).copied()
    }

    /// The first byte at or after `pos` that is not whitespace.
    fn blank_end(&self, mut pos: usize) -> usize {
        while self.data.get(pos).copied().is_some_and(space) {
            pos += 1;
        }
        pos
    }

    fn skip(&mut self) {
        self.pos = self.blank_end(self.pos);
    }

    fn expect(&mut self, byte: u8) -> Option<()> {
        (self.peek()? == byte).then(|| self.pos += 1)
    }

    /// The member colon with the whitespace around it, in one local scan.
    fn colon(&mut self) -> Option<()> {
        let pos = self.blank_end(self.pos);
        if *self.data.get(pos)? != b':' {
            return None;
        }
        self.pos = self.blank_end(pos + 1);
        Some(())
    }

    /// Starts at the opening quote. Characters are the scanned bytes less one
    /// per escape, so the plain-byte loop advances only the position.
    fn string(&mut self) -> Option<()> {
        let start = self.pos + 1;
        let mut pos = start;
        let mut escapes = 0u64;
        loop {
            let byte = *self.data.get(pos)?;
            if byte == b'"' {
                break;
            }
            if byte == b'\\' {
                pos += 1;
                if !matches!(self.data.get(pos)?, b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't') {
                    return None;
                }
                escapes += 1;
            } else if !(32..=126).contains(&byte) {
                return None;
            }
            pos += 1;
        }
        self.pos = pos + 1;
        self.strings += 1;
        self.chars += (pos - start) as u64 - escapes;
        Some(())
    }

    fn number(&mut self) -> Option<()> {
        let mut pos = self.pos;
        let negative = self.data[pos] == b'-';
        if negative {
            pos += 1;
        }
        let start = pos;
        let mut n = 0i64;
        if self.data.get(pos) == Some(&b'0') {
            pos += 1;
        } else {
            while let Some(&byte @ b'0'..=b'9') = self.data.get(pos) {
                if pos - start == 18 {
                    return None;
                }
                n = n * 10 + i64::from(byte - b'0');
                pos += 1;
            }
        }
        if pos == start {
            return None;
        }
        if negative {
            n = -n;
        }
        self.sum = self.sum.checked_add(n)?;
        self.numbers += 1;
        self.pos = pos;
        Some(())
    }

    fn enter(&mut self, depth: u64) -> Option<()> {
        if depth > 64 {
            return None;
        }
        self.depth = self.depth.max(depth);
        self.pos += 1;
        self.skip();
        Some(())
    }

    /// After a member or element: true for a comma, false for the closing byte.
    fn separator(&mut self, close: u8) -> Option<bool> {
        let pos = self.blank_end(self.pos);
        let byte = *self.data.get(pos)?;
        if byte == b',' {
            self.pos = self.blank_end(pos + 1);
            return Some(true);
        }
        if byte != close {
            return None;
        }
        self.pos = pos + 1;
        Some(false)
    }

    fn object(&mut self, depth: u64) -> Option<()> {
        self.enter(depth)?;
        self.objects += 1;
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Some(());
        }
        loop {
            if self.peek()? != b'"' {
                return None;
            }
            self.string()?;
            self.colon()?;
            self.value(depth)?;
            if !self.separator(b'}')? {
                return Some(());
            }
        }
    }

    fn array(&mut self, depth: u64) -> Option<()> {
        self.enter(depth)?;
        self.arrays += 1;
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Some(());
        }
        loop {
            self.value(depth)?;
            if !self.separator(b']')? {
                return Some(());
            }
        }
    }

    /// One bounds check for the three bytes after the literal's first.
    fn literal(&mut self, rest: [u8; 3]) -> Option<()> {
        if self.data.get(self.pos + 1..self.pos + 4)? != rest {
            return None;
        }
        self.pos += 4;
        Some(())
    }

    fn value(&mut self, depth: u64) -> Option<()> {
        match self.peek()? {
            b'{' => self.object(depth + 1),
            b'[' => self.array(depth + 1),
            b'"' => self.string(),
            b'-' | b'0'..=b'9' => self.number(),
            b't' => {
                self.literal(*b"rue")?;
                self.literals += 1;
                Some(())
            }
            b'n' => {
                self.literal(*b"ull")?;
                self.literals += 1;
                Some(())
            }
            b'f' => {
                self.literal(*b"als")?;
                self.expect(b'e')?;
                self.literals += 1;
                Some(())
            }
            _ => None,
        }
    }
}

fn parse(data: &[u8]) -> Option<Stats<'_>> {
    let mut s = Stats { data, ..Stats::default() };
    s.skip();
    s.value(0)?;
    s.skip();
    (s.pos == data.len()).then_some(s)
}

fn main() -> ExitCode {
    match read_input().as_deref().and_then(parse) {
        Some(s) => {
            println!(
                "objects {} arrays {} strings {} chars {} numbers {} sum {} literals {} depth {}",
                s.objects, s.arrays, s.strings, s.chars, s.numbers, s.sum, s.literals, s.depth
            );
            ExitCode::SUCCESS
        }
        None => {
            println!("error");
            ExitCode::FAILURE
        }
    }
}
