#include "layout.h"

unsigned long read_aligned(struct aligned_payload payload) {
    return payload.marker + payload.count + payload.tail + payload.end;
}
