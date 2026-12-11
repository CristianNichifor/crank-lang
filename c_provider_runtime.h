#ifndef UNI_PROVIDER_RUNTIME_H
#define UNI_PROVIDER_RUNTIME_H
/* Native provider primitive, also embedded by provider-enabled native builds.
   Static lifetime/effect and typed child cleanup checks live in the compiler. */
#include "uni_allocator_provider.h"
#include <stdlib.h>
#include <string.h>
#define UNI_PROVIDER_GENERATION_MAX UINT32_C(0x7ffffff)
#define UNI_PROVIDER_AUTHORITY_TAG (UINT64_C(1) << 63)
#define UNI_PROVIDER_ALLOCATION_LIMIT (UINT64_C(64) * 1024 * 1024)
typedef enum { UNI_PROVIDER_FREE, UNI_PROVIDER_RESERVED, UNI_PROVIDER_OPEN,
    UNI_PROVIDER_BUSY, UNI_PROVIDER_CLOSING, UNI_PROVIDER_RETIRED } uni_provider_phase;
typedef struct {
    uni_provider_phase phase;
    uint32_t generation;
    const uni_allocator_provider_v1 *descriptor;
    void *state;
    uint64_t live;
} uni_provider_slot;
typedef struct {
    uni_provider_slot slots[8];
    uint64_t live_allocations;
    unsigned provider_active, foreign_active;
} uni_provider_runtime;
typedef struct { uint64_t size; uint32_t next, state; } uni_provider_block;
_Static_assert(sizeof(uni_provider_block) == 16, "provider header must occupy 16 bytes");
typedef enum { UNI_PROVIDER_KIND_SYSTEM, UNI_PROVIDER_KIND_ARENA,
    UNI_PROVIDER_KIND_NATIVE } uni_provider_authority_kind;
static __attribute__((unused)) inline void uni_provider_trap(void) { abort(); }
/* All host entry adapters and foreign-call adapters must call this guard. */
static __attribute__((unused)) inline void uni_provider_entry_guard(const uni_provider_runtime *runtime) {
    if (runtime->provider_active || runtime->foreign_active) uni_provider_trap();
}
static __attribute__((unused)) inline uni_provider_authority_kind uni_provider_kind(uint64_t authority) {
    uint64_t token = authority & ~UNI_PROVIDER_AUTHORITY_TAG;
    if (!authority) return UNI_PROVIDER_KIND_SYSTEM;
    if (!token || token > UINT32_C(0x7fffffff) || !(token & 15) ||
        (token & 15) > 8 || !(token >> 4)) uni_provider_trap();
    return authority & UNI_PROVIDER_AUTHORITY_TAG ? UNI_PROVIDER_KIND_NATIVE : UNI_PROVIDER_KIND_ARENA;
}
static __attribute__((unused)) inline uni_provider_slot *uni_provider_lookup(uni_provider_runtime *runtime, uint64_t authority) {
    uni_provider_entry_guard(runtime);
    if (uni_provider_kind(authority) != UNI_PROVIDER_KIND_NATIVE) uni_provider_trap();
    uint32_t token = (uint32_t)authority;
    uni_provider_slot *slot = &runtime->slots[(token & 15)-1];
    if (slot->phase != UNI_PROVIDER_OPEN || slot->generation != token >> 4) uni_provider_trap();
    return slot;
}
static __attribute__((unused)) inline void uni_provider_clear(uni_provider_slot *slot) {
    slot->descriptor = NULL; slot->state = NULL; slot->live = 0;
    slot->phase = slot->generation == UNI_PROVIDER_GENERATION_MAX ? UNI_PROVIDER_RETIRED : UNI_PROVIDER_FREE;
}
static __attribute__((unused)) inline uint64_t uni_provider_open(uni_provider_runtime *runtime, const uni_allocator_provider_v1 *descriptor) {
    uni_provider_entry_guard(runtime);
    if (!descriptor || descriptor->abi_version != UNI_ALLOCATOR_PROVIDER_ABI_VERSION ||
        descriptor->struct_size != sizeof(*descriptor) || !descriptor->open ||
        !descriptor->allocate || !descriptor->release || !descriptor->close) uni_provider_trap();
    for (unsigned i = 0; i < 8; ++i) {
        uni_provider_slot *slot = &runtime->slots[i];
        if (slot->phase != UNI_PROVIDER_FREE) continue;
        if (slot->generation >= UNI_PROVIDER_GENERATION_MAX) {
            slot->phase = UNI_PROVIDER_RETIRED; continue;
        }
        ++slot->generation; slot->phase = UNI_PROVIDER_RESERVED;
        slot->descriptor = descriptor; slot->state = NULL; slot->live = 0;
        void *state = NULL;
        runtime->provider_active = 1;
        int result = descriptor->open(&state);
        runtime->provider_active = 0;
        if (result != 0 && result != 1) uni_provider_trap();
        if (result == 1) { uni_provider_clear(slot); return 0; }
        slot->state = state; slot->phase = UNI_PROVIDER_OPEN;
        return UNI_PROVIDER_AUTHORITY_TAG | ((uint64_t)slot->generation << 4) | (i+1);
    }
    return 0;
}
/* Logical zero is a real 16-byte physical allocation. Only the requested
   initialized byte prefix is zeroed; typed initialization remains a caller job. */
static __attribute__((unused)) inline void *uni_provider_allocate(uni_provider_runtime *runtime, uint64_t authority,
                                         uint64_t bytes, uint64_t initialized_bytes) {
    uni_provider_slot *slot = uni_provider_lookup(runtime, authority);
    if (initialized_bytes > bytes) uni_provider_trap();
    if (bytes > UNI_PROVIDER_ALLOCATION_LIMIT) return NULL;
    uint64_t rounded = (bytes + 15) & ~UINT64_C(15);
    if (rounded > SIZE_MAX - 16) return NULL;
    if (slot->live == UINT64_MAX || runtime->live_allocations == UINT64_MAX) uni_provider_trap();
    slot->phase = UNI_PROVIDER_BUSY; runtime->provider_active = 1;
    void *base = slot->descriptor->allocate(slot->state, (size_t)rounded + 16, 16);
    runtime->provider_active = 0; slot->phase = UNI_PROVIDER_OPEN;
    if (!base) return NULL;
    if ((uintptr_t)base & 15) uni_provider_trap();
    uni_provider_block *block = base;
    block->size = rounded; block->next = 1; block->state = (uint32_t)authority << 1;
    ++slot->live; ++runtime->live_allocations;
    void *payload = block+1;
    if (initialized_bytes) memset(payload, 0, (size_t)initialized_bytes);
    return payload;
}
/* Only readable live pointers from this instance are admissible. Header tags
   cannot validate dangling pointers or prove absence of storage reuse. */
static __attribute__((unused)) inline uint64_t uni_provider_allocation_authority(const void *payload) {
    if (!payload) uni_provider_trap();
    const uni_provider_block *block = (const uni_provider_block *)payload-1;
    if (block->next != 1 || (block->state & 1)) uni_provider_trap();
    uint64_t authority = UNI_PROVIDER_AUTHORITY_TAG | (block->state >> 1);
    if (uni_provider_kind(authority) != UNI_PROVIDER_KIND_NATIVE) uni_provider_trap();
    return authority;
}
static __attribute__((unused)) inline void uni_provider_release(uni_provider_runtime *runtime, void *payload) {
    uni_provider_entry_guard(runtime);
    if (!payload) return;
    uint64_t authority = uni_provider_allocation_authority(payload);
    uni_provider_slot *slot = uni_provider_lookup(runtime, authority);
    uni_provider_block *block = (uni_provider_block *)payload-1;
    if (!slot->live || !runtime->live_allocations || block->size > UNI_PROVIDER_ALLOCATION_LIMIT ||
        (block->size & 15) || block->size > SIZE_MAX-16) uni_provider_trap();
    /* Capture everything before release: the callback may immediately unmap it. */
    void *base = block;
    size_t physical_bytes = (size_t)block->size + 16;
    void *state = slot->state;
    void (*release)(void *, void *, size_t, size_t) = slot->descriptor->release;
    block->state |= 1;
    slot->phase = UNI_PROVIDER_BUSY; runtime->provider_active = 1;
    release(state, base, physical_bytes, 16);
    runtime->provider_active = 0;
    --slot->live; --runtime->live_allocations; slot->phase = UNI_PROVIDER_OPEN;
}
/* Slab relocation moves exactly initialized_bytes. Caller has validated typed
   ownership; this primitive never clones or drops nested children. */
static __attribute__((unused)) inline int uni_provider_grow(uni_provider_runtime *runtime, void **owner,
                                    uint64_t bytes, uint64_t initialized_bytes) {
    uni_provider_entry_guard(runtime);
    if (!owner || !*owner) uni_provider_trap();
    uint64_t authority = uni_provider_allocation_authority(*owner);
    (void)uni_provider_lookup(runtime, authority);
    uni_provider_block *old = (uni_provider_block *)*owner-1;
    if (initialized_bytes > old->size || initialized_bytes > bytes) uni_provider_trap();
    void *replacement = uni_provider_allocate(runtime, authority, bytes, 0);
    if (!replacement) return 0;
    if (initialized_bytes) memcpy(replacement, *owner, (size_t)initialized_bytes);
    void *previous = *owner;
    *owner = replacement;
    uni_provider_release(runtime, previous);
    return 1;
}
static __attribute__((unused)) inline void uni_provider_close(uni_provider_runtime *runtime, uint64_t *owner) {
    uni_provider_entry_guard(runtime);
    if (!owner) uni_provider_trap();
    if (!*owner) return;
    uni_provider_slot *slot = uni_provider_lookup(runtime, *owner);
    if (slot->live) uni_provider_trap();
    *owner = 0;
    slot->phase = UNI_PROVIDER_CLOSING; runtime->provider_active = 1;
    slot->descriptor->close(slot->state);
    runtime->provider_active = 0;
    uni_provider_clear(slot);
}
#endif
