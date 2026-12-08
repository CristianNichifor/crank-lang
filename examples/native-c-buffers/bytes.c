#include <stddef.h>
#include <stdint.h>

uint64_t byte_sum(const uint8_t *bytes, size_t length) {
    uint64_t sum = 0;
    for (size_t i = 0; i < length; ++i) sum += bytes[i];
    return sum;
}

void byte_increment(uint8_t *bytes, size_t length) {
    for (size_t i = 0; i < length; ++i) bytes[i] = (uint8_t)(bytes[i] + 1u);
}
