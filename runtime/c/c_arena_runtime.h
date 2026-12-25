/* Explicit allocation-domain runtime. Tags route live blocks; static lifetime
   checks, not generations, establish validity after storage reuse. The live
   count uses the atomic macros of c_runtime.h, since pooled tasks allocate from
   the system heap together. The slots need no lock: a task that opens an arena
   runs on its caller, and spawns that share an arena never run together
   (SharedAllocatorBatches in arena_provenance.py). A program that several
   threads of a C host may enter has c_arena_slots_runtime.h instead. */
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
/* A slot never wears out: after the last generation comes 1 again, as 0 marks
   a slot never used. The checker proves that no token outlives its arena, so
   the generation only backs that proof; a token that unsafe or provider code
   kept can match again once in a full cycle. */
/* The or keeps the range of the result visible to the compiler, which then drops
   the check of the token. */
#define UNI_ARENA_NEXT_GENERATION(slot) ((((slot)->generation+1) & UNI_ARENA_GENERATION_MAX) \
    | !(((slot)->generation+1) & UNI_ARENA_GENERATION_MAX))
UNI_RUNTIME_STORAGE uni_u64 uni_live_allocations UNI_RUNTIME_INIT(= 0);
typedef struct { uni_u64 size; uni_u32 next; uni_u32 state; } uni_domain_block;
_Static_assert(sizeof(uni_domain_block)==16, "domain header must occupy 16 bytes");
typedef struct { unsigned char *backing; uni_u64 budget, used, live; uni_u32 generation; } uni_arena_slot;
UNI_RUNTIME_STORAGE uni_arena_slot uni_arenas[8];
/* A pool task opens no arena: the compiler keeps such a task on its caller. A
   threaded build takes a slot atomically all the same, so a mistake there
   cannot give one slot to two tasks. */
#if UNI_THREADS
UNI_RUNTIME_STORAGE unsigned char uni_arenas_taken[8];
#define UNI_ARENA_TAKE(i) (!__atomic_exchange_n(&uni_arenas_taken[i],1,__ATOMIC_ACQUIRE))
#define UNI_ARENA_GIVE(slot) __atomic_store_n(&uni_arenas_taken[(slot)-uni_arenas],0,__ATOMIC_RELEASE)
#else
#define UNI_ARENA_TAKE(i) (!uni_arenas[i].backing)
#define UNI_ARENA_GIVE(slot) ((void)0)
#endif
/* Every arena token is live and every allocation is released before its arena
   is reset or destroyed: the checker proves both (arena provenance and owner
   analysis), and these runtime checks back that proof. A no-trap object (the
   kernel target) may hold no trap instruction, so there a failed check refuses
   the operation instead: a lookup finds no slot, an allocation fails, and a
   reset, destroy or release leaves memory as it was, never reusing it. */
#ifdef UNI_NO_TRAP
#define UNI_ARENA_CHECK(failed, refusal) do { if (failed) refusal; } while (0)
#else
#define UNI_ARENA_CHECK(failed, refusal) do { if (failed) uni_trap(); } while (0)
#endif
/* A generation fits 27 bits, so comparing all of token>>4 with it also refuses
   a token above 0x7fffffff. */
static inline __attribute__((always_inline, unused)) uni_arena_slot *uni_arena_lookup(uni_u64 token) {
    uni_u32 index=(uni_u32)(token & 15)-1;
    UNI_ARENA_CHECK(index>=8, return 0);
    uni_arena_slot *slot=&uni_arenas[index];
    UNI_ARENA_CHECK(!slot->backing || (uni_u64)(slot->generation & UNI_ARENA_GENERATION_MAX)!=(token>>4), return 0);
    return slot;
}
#ifndef UNI_REGION_ONLY
#ifdef __wasm__
extern unsigned char __heap_base;
/* Released blocks only, so a search never walks live blocks. A release pushes
   on the recent list. The next allocation takes the last one released that has
   its size and sorts those it passes into lists by size: one per multiple of 16
   below 256, then one per power of two, [256, 512) up to the limit. Bit i is set
   while list i may hold a block; a search clears it when it finds the list
   empty. No sorted block is larger than the bound, so memory that only grows
   skips the search. */
#define UNI_DOMAIN_BLOCK(address) ((uni_domain_block *)(unsigned long)(address))
UNI_RUNTIME_STORAGE uni_u32 uni_domain_recent UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE uni_u32 uni_domain_free[35] UNI_RUNTIME_INIT(= {0});
UNI_RUNTIME_STORAGE uni_u64 uni_domain_filled UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE uni_u64 uni_domain_bound UNI_RUNTIME_INIT(= 0);
static __attribute__((unused)) uni_u32 uni_domain_list(uni_u32 size) {
    return size<256 ? size>>4 : 39-(uni_u32)__builtin_clz(size);
}
static __attribute__((noinline, unused)) uni_u32 uni_domain_take(uni_u32 size) {
    /* One released block and no other: a loop that frees a large block and
       allocates a smaller one. */
    uni_u32 only=uni_domain_recent;
    if (only && !UNI_DOMAIN_BLOCK(only)->next && !uni_domain_filled && UNI_DOMAIN_BLOCK(only)->size>=size) {
        uni_domain_recent=0;
        return only;
    }
    for (uni_u32 address; (address=uni_domain_recent);) {
        uni_domain_block *block=UNI_DOMAIN_BLOCK(address);
        uni_domain_recent=block->next;
        if (block->size==size) return address;
        uni_u32 list=uni_domain_list((uni_u32)block->size);
        uni_domain_filled|=1ULL<<list;
        if (block->size>uni_domain_bound) uni_domain_bound=block->size;
        block->next=uni_domain_free[list]; uni_domain_free[list]=address;
    }
    if (size>uni_domain_bound) return 0;
    /* Only in a power-of-two list can a block be too small for a request of that
       list. A few blocks are looked at first; the rest only before memory grows. */
    uni_u32 list=uni_domain_list(size), near=8, *link=&uni_domain_free[list];
    for (; near && *link; --near, link=&UNI_DOMAIN_BLOCK(*link)->next) {
        uni_u32 address=*link;
        if (UNI_DOMAIN_BLOCK(address)->size>=size) { *link=UNI_DOMAIN_BLOCK(address)->next; return address; }
    }
    /* Every block of a later list is large enough. */
    for (uni_u64 later; (later=uni_domain_filled&(~1ULL<<list));) {
        list=(uni_u32)__builtin_ctzll(later);
        uni_u32 address=uni_domain_free[list];
        if (address) uni_domain_free[list]=UNI_DOMAIN_BLOCK(address)->next;
        if (!uni_domain_free[list]) uni_domain_filled&=~(1ULL<<list);
        if (address) return address;
    }
    for (; *link; link=&UNI_DOMAIN_BLOCK(*link)->next) {
        uni_u32 address=*link;
        if (UNI_DOMAIN_BLOCK(address)->size>=size) { *link=UNI_DOMAIN_BLOCK(address)->next; return address; }
    }
    uni_domain_bound=size-16;
    return 0;
}
UNI_RUNTIME_STORAGE uni_u64 uni_heap_end UNI_RUNTIME_INIT(= 0);
#endif
static __attribute__((unused)) void *uni_allocate(uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT) return 0;
    bytes=(bytes+15)&~15ULL;
    uni_domain_block *block;
#ifdef __wasm__
    uni_u32 reused=uni_domain_recent;
    if (reused && UNI_DOMAIN_BLOCK(reused)->size==bytes) uni_domain_recent=UNI_DOMAIN_BLOCK(reused)->next;
    else if (reused || bytes<=uni_domain_bound) reused=uni_domain_take((uni_u32)bytes);
    if (reused) {
        block=UNI_DOMAIN_BLOCK(reused); block->next=0;
        block->state=0; ++uni_live_allocations; return block+1;
    }
    uni_u64 start=uni_heap_end;
    if (!start) start=((uni_u64)(unsigned long)&__heap_base+15)&~15ULL;
    uni_u64 end=start+16+bytes;
    if (end>0xffffffffULL) return 0;
    uni_u64 current=(uni_u64)__builtin_wasm_memory_size(0)*65536ULL;
    if (end>current && __builtin_wasm_memory_grow(0,(end-current+65535)/65536)==(__SIZE_TYPE__)-1) return 0;
    block=(uni_domain_block *)(unsigned long)start;
    block->next=0; uni_heap_end=end;
#else
    block=malloc((size_t)(16+bytes));
    if (!block) return 0;
    block->next=0;
#endif
    block->size=bytes; block->state=0; UNI_COUNT_UP(uni_live_allocations);
    UNI_ALLOC_PROFILE_ALLOCATE(0,bytes);
    return block+1;
}
#endif
/* A native build inlines the arena path into the caller; a heap block, a
   released block or a refused token goes to uni_release_block, which checks
   the state again. Inlined callers cost Clang Wasm more than they save, so
   there uni_release is this one function. */
#ifdef __wasm__
#define UNI_RELEASE_BLOCK static __attribute__((unused))
#else
#define UNI_RELEASE_BLOCK static __attribute__((noinline, unused))
#endif
UNI_RELEASE_BLOCK void uni_release_block(uni_domain_block *block) {
    UNI_ARENA_CHECK(block->state&1, return);
    uni_u32 token=block->state>>1;
    if (token) {
        uni_arena_slot *slot=uni_arena_lookup(token);
        UNI_ARENA_CHECK(!slot || !slot->live, return);
        --slot->live; block->state|=1; UNI_COUNT_DOWN(uni_live_allocations);
        UNI_ALLOC_PROFILE_RELEASE(1,block->size);
        return;
    }
#ifdef UNI_REGION_ONLY
    UNI_ARENA_CHECK(1, return);
#else
    block->state=1; UNI_COUNT_DOWN(uni_live_allocations);
    UNI_ALLOC_PROFILE_RELEASE(0,block->size);
#ifdef __wasm__
    block->next=uni_domain_recent; uni_domain_recent=(uni_u32)(unsigned long)block;
#else
    free(block);
#endif
#endif
}
#ifdef __wasm__
static __attribute__((unused)) void uni_release(void *pointer) {
    if (pointer) uni_release_block(((uni_domain_block *)pointer)-1);
}
#else
static inline __attribute__((unused)) void uni_release(void *pointer) {
    if (!pointer) return;
    uni_domain_block *block=((uni_domain_block *)pointer)-1;
    uni_u32 state=block->state;
    if (!(state&1) && state>1) {
        uni_arena_slot *slot=uni_arena_lookup(state>>1);
        if (slot && slot->live) {
            --slot->live; block->state=state|1; UNI_COUNT_DOWN(uni_live_allocations);
            UNI_ALLOC_PROFILE_RELEASE(1,block->size);
            return;
        }
    }
    uni_release_block(block);
}
#endif
#if !defined(UNI_REGION_ONLY) && !defined(__wasm__) && !defined(UNI_MEMORY_LIMIT) && !defined(UNI_ALLOC_PROFILE)
/* Of a block from uni_allocate, never one of an arena; a null pointer allocates.
   It charges no limit and no profile, so those builds do not have it. */
static __attribute__((unused)) void *uni_resize(void *pointer, uni_u64 bytes) {
    bytes=(bytes+15)&~15ULL;
    uni_domain_block *old=pointer ? ((uni_domain_block *)pointer)-1 : 0;
    uni_domain_block *block=realloc(old,(size_t)(16+bytes));
    if (!block) return 0;
    if (!old) { block->next=0; block->state=0; }
    block->size=bytes; UNI_COUNT_ADD(uni_live_allocations,!old);
    return block+1;
}
#endif
#ifndef UNI_REGION_ONLY
static __attribute__((unused)) uni_u64 uni_arena_create(uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT) return 0;
    for (uni_u32 i=0; i<8; ++i) {
        uni_arena_slot *slot=&uni_arenas[i];
        if (!UNI_ARENA_TAKE(i)) continue;
        uni_u32 generation=UNI_ARENA_NEXT_GENERATION(slot);
        unsigned char *backing=uni_allocate(bytes);
        if (!backing) { UNI_ARENA_GIVE(slot); return 0; }
        slot->backing=backing; slot->budget=bytes; slot->used=0; slot->live=0;
        slot->generation=generation|UNI_ARENA_OWNED_BACKING;
        return ((uni_u64)generation<<4)|(i+1);
    }
    return 0;
}
#endif
static __attribute__((unused)) uni_u64 uni_arena_from_slice(unsigned char *backing, uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT || !backing || ((__SIZE_TYPE__)backing & 15)) return 0;
    for (uni_u32 i=0; i<8; ++i) {
        uni_arena_slot *slot=&uni_arenas[i];
        if (!UNI_ARENA_TAKE(i)) continue;
        uni_u32 generation=UNI_ARENA_NEXT_GENERATION(slot);
        slot->backing=backing; slot->budget=bytes; slot->used=0; slot->live=0;
        slot->generation=generation;
        return ((uni_u64)generation<<4)|(i+1);
    }
    return 0;
}
static inline __attribute__((always_inline, unused)) void *uni_arena_allocate(uni_u64 token, uni_u64 bytes) {
    uni_arena_slot *slot=uni_arena_lookup(token);
    if (!slot || bytes>UNI_ALLOCATION_LIMIT) return 0;
    uni_u64 payload=(bytes+15)&~15ULL;
    uni_u64 charge=16+payload;
    if (charge>slot->budget-slot->used) return 0;
    uni_domain_block *block=(uni_domain_block *)(slot->backing+slot->used);
    block->size=payload; block->next=0; block->state=(uni_u32)token<<1;
    slot->used+=charge; ++slot->live; UNI_COUNT_UP(uni_live_allocations);
    UNI_ALLOC_PROFILE_ALLOCATE(1,payload);
    return block+1;
}
static __attribute__((unused)) uni_u32 uni_allocation_domain(void *original) {
    return original ? (((uni_domain_block *)original)-1)->state>>1 : 0;
}
static inline __attribute__((always_inline, unused)) void *uni_allocate_from(uni_u64 authority, uni_u64 bytes) {
    if (authority) return uni_arena_allocate(authority,bytes);
#ifdef UNI_REGION_ONLY
    return 0;
#else
    return uni_allocate(bytes);
#endif
}

static __attribute__((unused)) void *uni_allocate_like(void *original, uni_u64 bytes) {
    uni_u32 token=uni_allocation_domain(original);
    if (token) return uni_arena_allocate(token,bytes);
#ifdef UNI_REGION_ONLY
    return 0;
#else
    return uni_allocate(bytes);
#endif
}
static __attribute__((unused)) uni_u64 uni_arena_remaining(uni_u64 token) {
    uni_arena_slot *slot=uni_arena_lookup(token);
    if (!slot) return 0;
    return slot->budget-slot->used;
}
static __attribute__((unused)) void uni_arena_scrub_region(uni_arena_slot *slot) {
    if (!(slot->generation & UNI_ARENA_OWNED_BACKING) && slot->used) {
#if defined(UNI_FREESTANDING) && !defined(__wasm__)
        /* No libc memset in a native freestanding object; volatile keeps the
           compiler from turning the loop back into a memset call. */
        volatile unsigned char *bytes=slot->backing;
        for (uni_u64 i=0; i<slot->used; ++i) bytes[i]=0;
#else
        memset(slot->backing,0,(__SIZE_TYPE__)slot->used);
#endif
    }
}
static __attribute__((unused)) void uni_arena_reset(uni_u64 token) {
    uni_arena_slot *slot=uni_arena_lookup(token);
    if (!slot) return;
    UNI_ARENA_CHECK(slot->live, return);
    uni_arena_scrub_region(slot);
    slot->used=0;
}
static __attribute__((unused)) void uni_arena_destroy(uni_u64 token) {
    if (!token) return;
    uni_arena_slot *slot=uni_arena_lookup(token);
    if (!slot) return;
    UNI_ARENA_CHECK(slot->live, return);
#ifndef UNI_REGION_ONLY
    /* Read before the scrub, as Clang must assume that the scrub writes it. */
    uni_u32 owned=slot->generation & UNI_ARENA_OWNED_BACKING;
#endif
    uni_arena_scrub_region(slot);
#ifndef UNI_REGION_ONLY
    if (owned) uni_release(slot->backing);
#endif
    slot->backing=0; slot->budget=0; slot->used=0;
    UNI_ARENA_GIVE(slot);
}
