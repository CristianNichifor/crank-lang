#include "layout.h"

__UINT64_TYPE__ read_aligned(struct aligned_payload payload) {
    return payload.marker + payload.count + payload.tail + payload.end;
}
