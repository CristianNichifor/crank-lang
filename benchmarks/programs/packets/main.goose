import os;

fn reject(message: const u8[:]) {
    print(message);
    exit(1);
}

fn main() {
    var input: u8[>..] = [];
    let limit: i64 = 64 * 1024 * 1024;
    read_stdin(input, limit + 1);
    if input.len > limit { reject("allocation failed"); }

    var frames: i64 = 0;
    var payload: i64 = 0;
    var tags: i64[3] = [0, 0, 0];
    var digest: u32 = 1;
    var offset: i64 = 0;
    while offset < input.len {
        let remaining = input.len - offset;
        if remaining < 3 { reject("truncated frame"); }
        let tag = input[offset];
        if tag < 1 || tag > 3 { reject("invalid tag"); }
        let length = input[offset + 1] + 256 * (input[offset + 2] as i64);
        if remaining < length + 4 { reject("truncated frame"); }

        // The trailer contributes to the stream digest but not the frame sum.
        let trailer = offset + 3 + length;
        var sum: u32 = 0;
        for i in offset..trailer {
            let byte = input[i] as u32;
            sum += byte;
            digest = (digest * 257 + byte) % 65521;
        }
        let checksum = input[trailer] as u32;
        if sum % 256 != checksum { reject("checksum mismatch"); }
        digest = (digest * 257 + checksum) % 65521;
        frames++;
        payload += length;
        tags[tag - 1]++;
        offset = trailer + 1;
    }
    print("frames ", frames, " bytes ", payload, " tags ", tags[0], " ", tags[1], " ", tags[2], " digest ", digest);
}
