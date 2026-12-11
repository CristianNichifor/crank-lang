/* Host input read into an explicit allocator; emitted only with the arena runtime. */
#ifndef UNI_FREESTANDING
/* Reading into an arena (SPEC.md, "Reading into an allocator"): an arena is a
   fixed bump region and nothing else allocates during the read, so the input
   is read straight into the free tail and only the bytes read are committed.
   No copy, no abandoned block; a failed read commits nothing and zeroes what
   it wrote, so slice-backed storage never keeps bytes of a failed read. */
#define UNI_READ_ARENA_BODY(READ) \
    uni_arena_slot *slot=uni_arena_lookup(authority); \
    uni_u64 room=(slot->budget-slot->used)&~15ULL; \
    uni_u64 capacity=room<16 ? 0 : room-16, used=0; \
    uni_domain_block *block=(uni_domain_block *)(slot->backing+slot->used); \
    uni_u8 *data=(uni_u8 *)(block+1); \
    *out=0; *length=0; \
    if (capacity>UNI_ALLOCATION_LIMIT) capacity=UNI_ALLOCATION_LIMIT; \
    while (1) { \
        int count; \
        if (used==capacity) { \
            uni_u8 extra; count=READ(&extra,1); \
            if (count>1) uni_trap(); \
            if (!count && room>=16) break; \
            if (used) memset(data,0,(__SIZE_TYPE__)used); \
            return count<0 ? (uni_str){"input read failed",17} : (uni_str){"allocation failed",17}; \
        } \
        count=READ(data+used,(uni_u32)(capacity-used)); \
        if (count<0) { \
            if (used) memset(data,0,(__SIZE_TYPE__)used); \
            return (uni_str){"input read failed",17}; \
        } \
        if (!count) break; \
        if ((uni_u32)count>capacity-used) uni_trap(); \
        used+=(uni_u32)count; \
    } \
    uni_u64 payload=(used+15)&~15ULL; \
    block->size=payload; block->next=0; block->state=(uni_u32)authority<<1; \
    slot->used+=16+payload; ++slot->live; ++uni_live_allocations; \
    UNI_ALLOC_PROFILE_ALLOCATE(1,payload); \
    *out=data; *length=used; \
    return (uni_str){0};
#ifdef UNI_NATIVE_AUTHORITY
/* A native provider exposes no free tail, so its result is read into system
   storage and copied once into an exact provider block. */
static uni_str uni_read_copy_to_provider(uni_u64 authority, uni_str error, uni_u8 **out, uni_u64 *length) {
    if (error.data) return error;
    uni_u8 *raw=*out;
    uni_u8 *fresh=uni_allocate_from(authority,*length);
    if (!fresh) { uni_release(raw); *out=0; *length=0; return (uni_str){"allocation failed",17}; }
    memcpy(fresh,raw,(__SIZE_TYPE__)*length);
    uni_release(raw); *out=fresh;
    return (uni_str){0};
}
#endif
static uni_str uni_read_all_from(uni_u64 authority, uni_u8 **out, uni_u64 *length) {
    if (!authority) return uni_read_all(out,length);
#ifdef UNI_NATIVE_AUTHORITY
    if (UNI_NATIVE_AUTHORITY(authority))
        return uni_read_copy_to_provider(authority,uni_read_all(out,length),out,length);
#endif
    UNI_READ_ARENA_BODY(uni_input)
}
#endif
