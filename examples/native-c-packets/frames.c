#include <stddef.h>
#include <stdint.h>

/* Borrow both pointers only during this call. The visitor sees a complete
 * frame, including its checksum. A nonzero reply stops delivery immediately. */
typedef int32_t (*frame_visitor)(void *, const uint8_t *, size_t);
struct Progress {
    size_t consumed;
    int32_t status;
};

struct Progress visit_frames(const uint8_t *wire, size_t remaining, void *state, frame_visitor visit) {
    size_t consumed = 0;
    while (remaining) {
        /* Leave a partial frame for the next read. Never replay a callback. */
        if (remaining < 3) return (struct Progress){consumed, 1};
        if (wire[0] < 1 || wire[0] > 3) return (struct Progress){consumed, 2};
        size_t length = 4 + (size_t)wire[1] + 256 * (size_t)wire[2];
        if (remaining < length) return (struct Progress){consumed, 1};

        int32_t status = visit(state, wire, length);
        if (status) return (struct Progress){consumed, status};
        wire += length;
        remaining -= length;
        consumed += length;
    }
    return (struct Progress){consumed, 0};
}
