use std::convert::TryFrom;
use std::io::{self, Read};
use std::process::ExitCode;

const INPUT_LIMIT: usize = 1024 * 1024;
const DEPTH_LIMIT: i32 = 32;

struct Parser<'a> {
    data: &'a [u8],
    pos: usize,
}

fn checked(value: i64) -> Result<i32, ()> {
    i32::try_from(value).map_err(|_| ())
}

impl Parser<'_> {
    fn peek(&self) -> Option<u8> {
        self.data.get(self.pos).copied()
    }

    fn skip_space(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\r')) {
            self.pos += 1;
        }
    }

    fn expression(&mut self, depth: i32) -> Result<i32, ()> {
        let (mut total, mut term) = (0i32, 0i32);
        let (mut subtract, mut multiply) = (false, false);
        loop {
            self.skip_space();
            let mut negatives = 0;
            while self.peek() == Some(b'-') {
                negatives += 1;
                if depth + negatives > DEPTH_LIMIT {
                    return Err(());
                }
                self.pos += 1;
                self.skip_space();
            }
            let mut value = 0;
            if self.peek() == Some(b'(') {
                if depth + negatives >= DEPTH_LIMIT {
                    return Err(());
                }
                self.pos += 1;
                value = self.expression(depth + negatives + 1)?;
                if self.peek() != Some(b')') {
                    return Err(());
                }
                self.pos += 1;
            } else {
                if !matches!(self.peek(), Some(b'0'..=b'9')) {
                    return Err(());
                }
                while let Some(c @ b'0'..=b'9') = self.peek() {
                    value = checked(i64::from(value) * 10 + i64::from(c - b'0'))?;
                    self.pos += 1;
                }
            }
            if negatives > 0 && value == i32::MIN {
                return Err(());
            }
            if negatives % 2 == 1 {
                value = -value;
            }
            term = if multiply {
                checked(i64::from(term) * i64::from(value))?
            } else {
                value
            };
            self.skip_space();
            let next = self.peek();
            multiply = next == Some(b'*');
            if !multiply {
                let left = i64::from(total);
                let right = i64::from(term);
                total = checked(if subtract { left - right } else { left + right })?;
                if matches!(next, None | Some(b'\n' | b')')) {
                    return Ok(total);
                }
                subtract = next == Some(b'-');
                if !subtract && next != Some(b'+') {
                    return Err(());
                }
            }
            self.pos += 1;
        }
    }

    fn evaluate(&mut self) -> Result<(i32, i32), ()> {
        let (mut count, mut sum) = (0, 0);
        loop {
            self.skip_space();
            if self.peek().is_none() {
                break;
            }
            if self.peek() != Some(b'\n') {
                sum = checked(i64::from(sum) + i64::from(self.expression(0)?))?;
                count += 1;
                if self.peek().is_none() {
                    break;
                }
                if self.peek() != Some(b'\n') {
                    return Err(());
                }
            }
            self.pos += 1;
        }
        Ok((count, sum))
    }
}

fn evaluate_stdin() -> Result<(i32, i32), ()> {
    let mut data = Vec::new();
    io::stdin()
        .lock()
        .take(INPUT_LIMIT as u64 + 1)
        .read_to_end(&mut data)
        .map_err(|_| ())?;
    if data.len() > INPUT_LIMIT {
        return Err(());
    }
    Parser {
        data: &data,
        pos: 0,
    }
    .evaluate()
}

fn main() -> ExitCode {
    match evaluate_stdin() {
        Ok((count, sum)) => {
            println!("{count} {sum}");
            ExitCode::SUCCESS
        }
        Err(()) => {
            println!("error");
            ExitCode::FAILURE
        }
    }
}
