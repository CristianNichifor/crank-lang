#include "adapter.h"
#include <string.h>
#include <zstd.h>

/* All four arguments come from two borrowed slices. No pointer escapes.
   Keep the size_t error encoding inside C and return a signed byte count. */
static int64_t result(size_t size, size_t released) {
    if (ZSTD_isError(size) || ZSTD_isError(released) || size > INT64_MAX) return -1;
    return (int64_t)size;
}

int64_t zstd_pack(const uint8_t *source, size_t length, uint8_t *into, size_t capacity) {
    ZSTD_CCtx *ctx = ZSTD_createCCtx();
    if (!ctx) return -1;
    size_t size = ZSTD_compressCCtx(ctx, into, capacity, source, length, 3);
    return result(size, ZSTD_freeCCtx(ctx));
}

int64_t zstd_unpack(const uint8_t *source, size_t length, uint8_t *into, size_t capacity) {
    /* Require one standard frame, excluding skippable frames and suffixes. */
    if (length < 4 || memcmp(source, "\x28\xb5\x2f\xfd", 4)) return -1;
    size_t frame = ZSTD_findFrameCompressedSize(source, length);
    if (ZSTD_isError(frame) || frame != length) return -1;

    ZSTD_DCtx *ctx = ZSTD_createDCtx();
    if (!ctx) return -1;
    size_t size = ZSTD_decompressDCtx(ctx, into, capacity, source, length);
    return result(size, ZSTD_freeDCtx(ctx));
}
