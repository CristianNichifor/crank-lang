/* Arena slots of a native build whose functions several threads may call
   (c_concurrent.py puts this in). An atomic
   claim gives a slot to one owner; until the owner gives it back, only the
   owner's calls touch the slot, so the rest is plain code. A task may use an
   arena of its parent, so slots cannot be thread-local. */
#define UNI_ARENA_GENERATION_MAX 0x7fffffU
#define UNI_ARENA_INDEX_BITS 8
#ifdef UNI_FREESTANDING
#define UNI_ARENA_CLAIM_WORDS 1
#else
#define UNI_ARENA_CLAIM_WORDS 4
#endif
#define UNI_ARENA_SLOTS (UNI_ARENA_CLAIM_WORDS * 64)
/* One cache line each, so arenas of two threads do not slow each other down. */
typedef struct __attribute__((aligned(64))) { unsigned char *backing; uni_u64 budget, used, live; uni_u32 generation; } uni_arena_slot;
UNI_RUNTIME_STORAGE uni_arena_slot uni_arenas[UNI_ARENA_SLOTS];
/* Bit i is set while slot i has an owner. */
UNI_RUNTIME_STORAGE uni_u64 uni_arena_claims[UNI_ARENA_CLAIM_WORDS];
static __attribute__((unused)) uni_arena_slot *uni_arena_lookup(uni_u64 token) {
    uni_u32 index=(uni_u32)token & ((1U<<UNI_ARENA_INDEX_BITS)-1);
    UNI_ARENA_CHECK(index>=UNI_ARENA_SLOTS || token>0x7fffffffULL, return 0);
    uni_arena_slot *slot=&uni_arenas[index];
    UNI_ARENA_CHECK(!slot->backing || (slot->generation & UNI_ARENA_GENERATION_MAX)!=(uni_u32)(token>>UNI_ARENA_INDEX_BITS), return 0);
    return slot;
}
static __attribute__((unused)) uni_arena_slot *uni_arena_claim(void) {
    for (uni_u32 word=0; word<UNI_ARENA_CLAIM_WORDS; ++word) {
        uni_u64 claimed=__atomic_load_n(&uni_arena_claims[word],__ATOMIC_RELAXED);
        while (~claimed) {
            uni_u32 bit=(uni_u32)__builtin_ctzll(~claimed);
            if (__atomic_compare_exchange_n(&uni_arena_claims[word],&claimed,claimed|1ULL<<bit,1,__ATOMIC_ACQUIRE,__ATOMIC_RELAXED))
                return &uni_arenas[word*64+bit];
        }
    }
    return 0;
}
static __attribute__((unused)) void uni_arena_unclaim(uni_arena_slot *slot) {
    /* A slot retires rather than wrapping its generation: it keeps its claim. */
    if ((slot->generation & UNI_ARENA_GENERATION_MAX)==UNI_ARENA_GENERATION_MAX) return;
    uni_u32 index=(uni_u32)(slot-uni_arenas);
    __atomic_fetch_and(&uni_arena_claims[index/64],~(1ULL<<index%64),__ATOMIC_RELEASE);
}
static __attribute__((unused)) uni_u64 uni_arena_open(uni_arena_slot *slot, unsigned char *backing, uni_u64 bytes, uni_u32 owned) {
    uni_u32 generation=(slot->generation & UNI_ARENA_GENERATION_MAX)+1;
    slot->backing=backing; slot->budget=bytes; slot->used=0; slot->live=0;
    slot->generation=generation|owned;
    return ((uni_u64)generation<<UNI_ARENA_INDEX_BITS)|(uni_u32)(slot-uni_arenas);
}
#ifndef UNI_REGION_ONLY
static void *uni_allocate(uni_u64 bytes);
static __attribute__((unused)) uni_u64 uni_arena_create(uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT) return 0;
    uni_arena_slot *slot=uni_arena_claim();
    if (!slot) return 0;
    unsigned char *backing=uni_allocate(bytes);
    if (!backing) { uni_arena_unclaim(slot); return 0; }
    return uni_arena_open(slot,backing,bytes,UNI_ARENA_OWNED_BACKING);
}
#endif
static __attribute__((unused)) uni_u64 uni_arena_from_slice(unsigned char *backing, uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT || !backing || ((unsigned long)backing & 15)) return 0;
    uni_arena_slot *slot=uni_arena_claim();
    return slot ? uni_arena_open(slot,backing,bytes,0) : 0;
}
