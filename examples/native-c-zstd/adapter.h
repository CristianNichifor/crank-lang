#ifndef EXAMPLE_ZSTD_ADAPTER_H
#define EXAMPLE_ZSTD_ADAPTER_H

#include <stddef.h>
#include <stdint.h>

int64_t zstd_pack(const uint8_t *source, size_t length, uint8_t *into, size_t capacity);
int64_t zstd_unpack(const uint8_t *source, size_t length, uint8_t *into, size_t capacity);

#endif
