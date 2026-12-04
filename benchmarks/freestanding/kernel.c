#include <stdint.h>

uint32_t uni_checksum(uint32_t seed, uint32_t count) {
    const uint32_t mask = UINT32_C(16777215);
    uint32_t remaining = count > UINT32_C(1048576) ? UINT32_C(1048576) : count;
    uint32_t sample = ((seed ^ (seed >> 24)) & mask) | 1;
    uint32_t checksum = seed;
    while (remaining > 0) {
        sample = (sample ^ (sample << 7)) & mask;
        sample ^= sample >> 9;
        sample = (sample ^ (sample << 8)) & mask;
        checksum = ((checksum >> 3) | ((checksum & 7) << 29)) ^ sample ^ remaining;
        --remaining;
    }
    return checksum;
}
