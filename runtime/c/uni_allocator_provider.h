#ifndef UNI_ALLOCATOR_PROVIDER_H
#define UNI_ALLOCATOR_PROVIDER_H
#include <stddef.h>
#include <stdint.h>
/* Trusted native C ABI. Descriptor/code must remain immutable and alive. */
typedef struct uni_allocator_provider_v1 {
    uint32_t abi_version;
    uint32_t struct_size;
    int (*open)(void **state_out);
    void *(*allocate)(void *state, size_t bytes, size_t alignment);
    void (*release)(void *state, void *base, size_t bytes, size_t alignment);
    void (*close)(void *state);
} uni_allocator_provider_v1;
#define UNI_ALLOCATOR_PROVIDER_ABI_VERSION 1u
#endif
