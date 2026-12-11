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

    fn skip(&mut self) {
        while self.peek().is_some_and(space) {
            self.pos += 1;
        }
    }

    fn expect(&mut self, byte: u8) -> Option<()> {
        (self.peek()? == byte).then(|| self.pos += 1)
    }

    /// Starts at the opening quote.
    fn string(&mut self) -> Option<()> {
        let mut pos = self.pos + 1;
        let mut count = 0u64;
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
            } else if !(32..=126).contains(&byte) {
                return None;
            }
            pos += 1;
            count += 1;
        }
        self.pos = pos + 1;
        self.strings += 1;
        self.chars += count;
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
        self.skip();
        let byte = self.peek()?;
        self.pos += 1;
        if byte == b',' {
            self.skip();
            return Some(true);
        }
        (byte == close).then_some(false)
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
            self.skip();
            self.expect(b':')?;
            self.skip();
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

    fn literal(&mut self, rest: &[u8]) -> Option<()> {
        self.pos += 1;
        for &byte in rest {
            self.expect(byte)?;
        }
        self.literals += 1;
        Some(())
    }

    fn value(&mut self, depth: u64) -> Option<()> {
        match self.peek()? {
            b'{' => self.object(depth + 1),
            b'[' => self.array(depth + 1),
            b'"' => self.string(),
            b'-' | b'0'..=b'9' => self.number(),
            b't' => self.literal(b"rue"),
            b'n' => self.literal(b"ull"),
            b'f' => self.literal(b"alse"),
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
