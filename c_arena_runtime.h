/* Explicit allocation-domain runtime. Tags route live blocks; static lifetime
   checks, not generations, establish validity after storage reuse. */
#define UNI_ALLOCATION_LIMIT (64ULL * 1024ULL * 1024ULL)
#if defined(UNI_ALLOC_PROFILE) && !defined(__wasm__) && !defined(UNI_FREESTANDING)
#define UNI_ALLOC_PROFILE_ALLOCATE(domain,bytes) uni_alloc_profile_allocate(domain,bytes)
#define UNI_ALLOC_PROFILE_RELEASE(domain,bytes) uni_alloc_profile_release(domain,bytes)
#else
#define UNI_ALLOC_PROFILE_ALLOCATE(domain,bytes) ((void)0)
#define UNI_ALLOC_PROFILE_RELEASE(domain,bytes) ((void)0)
#endif
#define UNI_ARENA_GENERATION_MAX 0x7ffffffU
#define UNI_ARENA_OWNED_BACKING 0x80000000U
UNI_RUNTIME_STORAGE uni_u64 uni_live_allocations UNI_RUNTIME_INIT(= 0);
#ifndef UNI_MEMORY_FITS
/* --memory-limit: live heap bytes, each block rounded to 16, bounded at
   allocation. Without the define these expand to nothing. */
#ifdef UNI_MEMORY_LIMIT
UNI_RUNTIME_STORAGE uni_u64 uni_live_bytes UNI_RUNTIME_INIT(= 0);
#define UNI_MEMORY_FITS(n) ((n)<=UNI_MEMORY_LIMIT-uni_live_bytes)
#define UNI_MEMORY_CHARGE(n) (uni_live_bytes+=(n))
#define UNI_MEMORY_REFUND(n) (uni_live_bytes-=(n))
/* A reused block may exceed its request, so a live block notes the bytes it
   was charged in its otherwise unused next field. */
#define UNI_MEMORY_NOTE(block,n) ((block)->next=(uni_u32)(n))
#define UNI_MEMORY_NOTED(block) ((uni_u64)(block)->next)
#else
#define UNI_MEMORY_FITS(n) 1
#define UNI_MEMORY_CHARGE(n) ((void)0)
#define UNI_MEMORY_REFUND(n) ((void)0)
#define UNI_MEMORY_NOTE(block,n) ((void)0)
#define UNI_MEMORY_NOTED(block) 0
#endif
#endif
typedef struct { uni_u64 size; uni_u32 next; uni_u32 state; } uni_domain_block;
_Static_assert(sizeof(uni_domain_block)==16, "domain header must occupy 16 bytes");
typedef struct { unsigned char *backing; uni_u64 budget, used, live; uni_u32 generation; } uni_arena_slot;
UNI_RUNTIME_STORAGE uni_arena_slot uni_arenas[8];
static uni_arena_slot *uni_arena_lookup(uni_u64 token) {
    uni_u32 index=(uni_u32)(token & 15);
    if (!index || index>8 || token>0x7fffffffULL) uni_trap();
    uni_arena_slot *slot=&uni_arenas[index-1];
    if (!slot->backing || (slot->generation & UNI_ARENA_GENERATION_MAX)!=(uni_u32)(token>>4)) uni_trap();
    return slot;
}
#ifndef UNI_REGION_ONLY
#ifdef __wasm__
extern unsigned char __heap_base;
/* Released blocks only, so a search never walks live blocks. */
UNI_RUNTIME_STORAGE uni_u32 uni_domain_free UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE uni_u64 uni_heap_end UNI_RUNTIME_INIT(= 0);
#endif
static void *uni_allocate(uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT) return 0;
    bytes=(bytes+15)&~15ULL;
    uni_domain_block *block;
#ifdef __wasm__
    for (uni_u32 *link=&uni_domain_free; *link; link=&block->next) {
        block=(uni_domain_block *)(unsigned long)*link;
        if (block->size>=bytes && UNI_MEMORY_FITS(bytes)) {
            *link=block->next; block->next=0;
            block->state=0; ++uni_live_allocations; UNI_MEMORY_CHARGE(bytes); UNI_MEMORY_NOTE(block,bytes); return block+1;
        }
    }
    if (!UNI_MEMORY_FITS(bytes)) return 0;
    uni_u64 start=uni_heap_end;
    if (!start) start=((uni_u64)(unsigned long)&__heap_base+15)&~15ULL;
    uni_u64 end=start+16+bytes;
    if (end>0xffffffffULL) return 0;
    uni_u64 current=(uni_u64)__builtin_wasm_memory_size(0)*65536ULL;
    if (end>current && __builtin_wasm_memory_grow(0,(end-current+65535)/65536)==(__SIZE_TYPE__)-1) return 0;
    block=(uni_domain_block *)(unsigned long)start;
    block->next=0; uni_heap_end=end;
#else
    if (!UNI_MEMORY_FITS(bytes)) return 0;
    block=malloc((size_t)(16+bytes));
    if (!block) return 0;
    block->next=0;
#endif
    block->size=bytes; block->state=0; ++uni_live_allocations; UNI_MEMORY_CHARGE(bytes); UNI_MEMORY_NOTE(block,bytes);
    UNI_ALLOC_PROFILE_ALLOCATE(0,bytes);
    return block+1;
}
#endif
static void uni_release(void *pointer) {
    if (!pointer) return;
    uni_domain_block *block=((uni_domain_block *)pointer)-1;
    if (block->state&1) uni_trap();
    uni_u32 token=block->state>>1;
    if (token) {
        uni_arena_slot *slot=uni_arena_lookup(token);
        if (!slot->live) uni_trap();
        --slot->live; block->state|=1; --uni_live_allocations;
        UNI_ALLOC_PROFILE_RELEASE(1,block->size);
        return;
    }
#ifdef UNI_REGION_ONLY
    uni_trap();
#else
    block->state=1; --uni_live_allocations; UNI_MEMORY_REFUND(UNI_MEMORY_NOTED(block));
    UNI_ALLOC_PROFILE_RELEASE(0,block->size);
#ifdef __wasm__
    block->next=uni_domain_free; uni_domain_free=(uni_u32)(unsigned long)block;
#else
    free(block);
#endif
#endif
}
#ifndef UNI_REGION_ONLY
static uni_u64 uni_arena_create(uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT) return 0;
    for (uni_u32 i=0; i<8; ++i) {
        uni_arena_slot *slot=&uni_arenas[i];
        uni_u32 generation=slot->generation & UNI_ARENA_GENERATION_MAX;
        if (slot->backing || generation==UNI_ARENA_GENERATION_MAX) continue;
        unsigned char *backing=uni_allocate(bytes);
        if (!backing) return 0;
        slot->backing=backing; slot->budget=bytes; slot->used=0; slot->live=0;
        slot->generation=(generation+1)|UNI_ARENA_OWNED_BACKING;
        return ((uni_u64)(generation+1)<<4)|(i+1);
    }
    return 0;
}
#endif
static uni_u64 uni_arena_from_slice(unsigned char *backing, uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT || !backing || ((unsigned long)backing & 15)) return 0;
    for (uni_u32 i=0; i<8; ++i) {
        uni_arena_slot *slot=&uni_arenas[i];
        uni_u32 generation=slot->generation & UNI_ARENA_GENERATION_MAX;
        if (slot->backing || generation==UNI_ARENA_GENERATION_MAX) continue;
        slot->backing=backing; slot->budget=bytes; slot->used=0; slot->live=0;
        slot->generation=generation+1;
        return ((uni_u64)(generation+1)<<4)|(i+1);
    }
    return 0;
}
static void *uni_arena_allocate(uni_u64 token, uni_u64 bytes) {
    uni_arena_slot *slot=uni_arena_lookup(token);
    if (bytes>UNI_ALLOCATION_LIMIT) return 0;
    uni_u64 payload=(bytes+15)&~15ULL;
    uni_u64 charge=16+payload;
    if (charge>slot->budget-slot->used) return 0;
    uni_domain_block *block=(uni_domain_block *)(slot->backing+slot->used);
    block->size=payload; block->next=0; block->state=(uni_u32)token<<1;
    slot->used+=charge; ++slot->live; ++uni_live_allocations;
    UNI_ALLOC_PROFILE_ALLOCATE(1,payload);
    return block+1;
}
static uni_u32 uni_allocation_domain(void *original) {
    return original ? (((uni_domain_block *)original)-1)->state>>1 : 0;
}
static void *uni_allocate_from(uni_u64 authority, uni_u64 bytes) {
    if (authority) return uni_arena_allocate(authority,bytes);
#ifdef UNI_REGION_ONLY
    return 0;
#else
    return uni_allocate(bytes);
#endif
}

static void *uni_allocate_like(void *original, uni_u64 bytes) {
    uni_u32 token=uni_allocation_domain(original);
    if (token) return uni_arena_allocate(token,bytes);
#ifdef UNI_REGION_ONLY
    return 0;
#else
    return uni_allocate(bytes);
#endif
}
static uni_u64 uni_arena_remaining(uni_u64 token) {
    uni_arena_slot *slot=uni_arena_lookup(token);
    return slot->budget-slot->used;
}
static void uni_arena_scrub_region(uni_arena_slot *slot) {
    if (!(slot->generation & UNI_ARENA_OWNED_BACKING) && slot->used)
        memset(slot->backing,0,(__SIZE_TYPE__)slot->used);
}
static void uni_arena_reset(uni_u64 token) {
    uni_arena_slot *slot=uni_arena_lookup(token);
    if (slot->live) uni_trap();
    uni_arena_scrub_region(slot);
    slot->used=0;
}
static void uni_arena_destroy(uni_u64 token) {
    if (!token) return;
    uni_arena_slot *slot=uni_arena_lookup(token);
    if (slot->live) uni_trap();
    uni_arena_scrub_region(slot);
#ifndef UNI_REGION_ONLY
    if (slot->generation & UNI_ARENA_OWNED_BACKING) uni_release(slot->backing);
#endif
    slot->backing=0; slot->budget=0; slot->used=0;
}
