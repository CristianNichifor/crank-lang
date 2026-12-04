const input_limit = 1024 * 1024;
const depth_limit = 32;

extern "c" var stdin: *anyopaque;
extern "c" fn fread(ptr: [*]u8, size: usize, count: usize, stream: *anyopaque) usize;
extern "c" fn ferror(stream: *anyopaque) c_int;
extern "c" fn puts(text: [*:0]const u8) c_int;
extern "c" fn printf(format: [*:0]const u8, ...) c_int;

const Invalid = error{InvalidExpression};

fn checked(value: i64) Invalid!i32 {
    if (value < -2147483648 or value > 2147483647) return error.InvalidExpression;
    return @intCast(value);
}

const Summary = struct { count: i32 = 0, sum: i32 = 0 };

const Parser = struct {
    data: []const u8,
    pos: usize = 0,

    fn peek(p: *const Parser) i32 {
        return if (p.pos == p.data.len) -1 else p.data[p.pos];
    }

    fn skipSpace(p: *Parser) void {
        while (true) {
            switch (p.peek()) {
                ' ', '\t', '\r' => p.pos += 1,
                else => return,
            }
        }
    }

    fn expression(p: *Parser, depth: u32) Invalid!i32 {
        var total: i32 = 0;
        var term: i32 = 0;
        var subtract = false;
        var multiply = false;
        while (true) {
            p.skipSpace();
            var negatives: u32 = 0;
            while (p.peek() == '-') {
                negatives += 1;
                if (depth + negatives > depth_limit) return error.InvalidExpression;
                p.pos += 1;
                p.skipSpace();
            }
            var value: i32 = 0;
            if (p.peek() == '(') {
                if (depth + negatives >= depth_limit) return error.InvalidExpression;
                p.pos += 1;
                value = try p.expression(depth + negatives + 1);
                if (p.peek() != ')') return error.InvalidExpression;
                p.pos += 1;
            } else {
                var c = p.peek();
                if (c < '0' or c > '9') return error.InvalidExpression;
                while (c >= '0' and c <= '9') : (c = p.peek()) {
                    value = try checked(@as(i64, value) * 10 + (c - '0'));
                    p.pos += 1;
                }
            }
            if (negatives > 0 and value == -2147483648) return error.InvalidExpression;
            if (negatives % 2 == 1) value = -value;
            term = if (multiply) try checked(@as(i64, term) * value) else value;
            p.skipSpace();
            const c = p.peek();
            multiply = c == '*';
            if (!multiply) {
                const left: i64 = total;
                total = try checked(if (subtract) left - term else left + term);
                if (c == -1 or c == '\n' or c == ')') return total;
                subtract = c == '-';
                if (!subtract and c != '+') return error.InvalidExpression;
            }
            p.pos += 1;
        }
    }

    fn evaluate(p: *Parser) Invalid!Summary {
        var result: Summary = .{};
        while (true) {
            p.skipSpace();
            if (p.peek() == -1) return result;
            if (p.peek() != '\n') {
                const value = try p.expression(0);
                result.sum = try checked(@as(i64, result.sum) + value);
                result.count += 1;
                if (p.peek() == -1) return result;
                if (p.peek() != '\n') return error.InvalidExpression;
            }
            p.pos += 1;
        }
    }
};

var input: [input_limit + 1]u8 = undefined;

pub fn main() u8 {
    const n = fread(&input, 1, input.len, stdin);
    if (ferror(stdin) != 0 or n > input_limit) {
        _ = puts("error");
        return 1;
    }
    var parser: Parser = .{ .data = input[0..n] };
    const result = parser.evaluate() catch {
        _ = puts("error");
        return 1;
    };
    _ = printf("%d %d\n", @as(c_int, result.count), @as(c_int, result.sum));
    return 0;
}
