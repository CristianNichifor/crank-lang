/* Hosted allocation-domain runtime, selected only by Arena-using programs.
   Tags route live allocations; they do not detect stale pointers after reuse. */
#define UNI_ALLOCATION_LIMIT (64ULL * 1024ULL * 1024ULL)
#define UNI_ARENA_GENERATION_MAX 0x7ffffffU
static uni_u64 uni_live_allocations = 0;
typedef struct { uni_u64 size; uni_u32 next; uni_u32 state; } uni_domain_block;
_Static_assert(sizeof(uni_domain_block)==16, "domain header must occupy 16 bytes");
typedef struct { unsigned char *backing; uni_u64 budget, used, live; uni_u32 generation; } uni_arena_slot;
static uni_arena_slot uni_arenas[8];
static uni_arena_slot *uni_arena_lookup(uni_u64 token) {
    uni_u32 index=(uni_u32)(token & 15);
    if (!index || index>8 || token>0x7fffffffULL) uni_trap();
    uni_arena_slot *slot=&uni_arenas[index-1];
    if (!slot->backing || slot->generation!=(uni_u32)(token>>4)) uni_trap();
    return slot;
}
#ifdef __wasm__
extern unsigned char __heap_base;
static uni_u32 uni_domain_blocks=0;
static uni_u64 uni_heap_end=0;
#endif
static void *uni_allocate(uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT) return 0;
    bytes=(bytes+15)&~15ULL;
    uni_domain_block *block;
#ifdef __wasm__
    for (uni_u32 p=uni_domain_blocks; p; p=((uni_domain_block *)(unsigned long)p)->next) {
        block=(uni_domain_block *)(unsigned long)p;
        if (block->state==1 && block->size>=bytes) {
            block->state=0; ++uni_live_allocations; return block+1;
        }
    }
    uni_u64 start=uni_heap_end;
    if (!start) start=((uni_u64)(unsigned long)&__heap_base+15)&~15ULL;
    uni_u64 end=start+16+bytes;
    if (end>0xffffffffULL) return 0;
    uni_u64 current=(uni_u64)__builtin_wasm_memory_size(0)*65536ULL;
    if (end>current && __builtin_wasm_memory_grow(0,(end-current+65535)/65536)==(__SIZE_TYPE__)-1) return 0;
    block=(uni_domain_block *)(unsigned long)start;
    block->next=uni_domain_blocks; uni_domain_blocks=(uni_u32)start; uni_heap_end=end;
#else
    block=malloc((size_t)(16+bytes));
    if (!block) return 0;
    block->next=0;
#endif
    block->size=bytes; block->state=0; ++uni_live_allocations;
    return block+1;
}
static void uni_release(void *pointer) {
    if (!pointer) return;
    uni_domain_block *block=((uni_domain_block *)pointer)-1;
    if (block->state&1) uni_trap();
    uni_u32 token=block->state>>1;
    if (token) {
        uni_arena_slot *slot=uni_arena_lookup(token);
        if (!slot->live) uni_trap();
        --slot->live; block->state|=1; --uni_live_allocations;
        return;
    }
    block->state=1; --uni_live_allocations;
#ifndef __wasm__
    free(block);
#endif
}
static uni_u64 uni_arena_create(uni_u64 bytes) {
    if (!bytes || bytes>UNI_ALLOCATION_LIMIT) return 0;
    for (uni_u32 i=0; i<8; ++i) {
        uni_arena_slot *slot=&uni_arenas[i];
        if (slot->backing || slot->generation==UNI_ARENA_GENERATION_MAX) continue;
        unsigned char *backing=uni_allocate(bytes);
        if (!backing) return 0;
        slot->backing=backing; slot->budget=bytes; slot->used=0; slot->live=0;
        ++slot->generation;
        return ((uni_u64)slot->generation<<4)|(i+1);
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
    return block+1;
}
static uni_u32 uni_allocation_domain(void *original) {
    return original ? (((uni_domain_block *)original)-1)->state>>1 : 0;
}
static void *uni_allocate_like(void *original, uni_u64 bytes) {
    uni_u32 token=uni_allocation_domain(original);
    return token ? uni_arena_allocate(token,bytes) : uni_allocate(bytes);
}
static uni_u64 uni_arena_remaining(uni_u64 token) {
    uni_arena_slot *slot=uni_arena_lookup(token);
    return slot->budget-slot->used;
}
static void uni_arena_reset(uni_u64 token) {
    uni_arena_slot *slot=uni_arena_lookup(token);
    if (slot->live) uni_trap();
    slot->used=0;
}
static void uni_arena_destroy(uni_u64 token) {
    if (!token) return;
    uni_arena_slot *slot=uni_arena_lookup(token);
    if (slot->live) uni_trap();
    uni_release(slot->backing); slot->backing=0; slot->budget=0; slot->used=0;
}
