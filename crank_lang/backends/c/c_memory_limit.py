"""--memory-limit accounting for the C runtime headers.

A build without --memory-limit compiles c_runtime.h and c_arena_runtime.h as
they are, so its module.c and binaries match a build of the same program
without the feature. A limited build applies these edits to the runtime text;
each anchor occurs exactly once in its header, so a header change that moves
an anchor fails the build instead of silently dropping the accounting.
"""

EDITS = {'c_arena_runtime.h': [('#else\n    block->state=1; UNI_COUNT_DOWN(uni_live_allocations);\n',
                        '#else\n'
                        '    block->state=1; UNI_COUNT_DOWN(uni_live_allocations); '
                        'UNI_MEMORY_REFUND(UNI_MEMORY_NOTED(block));\n'),
                       ('#endif\n    block->size=bytes; block->state=0; UNI_COUNT_UP(uni_live_allocations);\n',
                        '#endif\n'
                        '    block->size=bytes; block->state=0; UNI_COUNT_UP(uni_live_allocations); '
                        'UNI_MEMORY_CHARGE(bytes); UNI_MEMORY_NOTE(block,bytes);\n'),
                       ('    block->next=0; uni_heap_end=end;\n#else\n',
                        '    block->next=0; uni_heap_end=end;\n'
                        '#else\n'
                        '    if (!UNI_MEMORY_FITS(bytes)) return 0;\n'),
                       ('        }\n        link=&block->next;\n    }\n',
                        '        }\n        link=&block->next;\n    }\n    if (!UNI_MEMORY_FITS(bytes)) return 0;\n'),
                       ('            *link=block->next; block->next=0;\n'
                        '            block->state=0; ++uni_live_allocations; return block+1;\n',
                        '            *link=block->next; block->next=0;\n'
                        '            block->state=0; ++uni_live_allocations; UNI_MEMORY_CHARGE(bytes); '
                        'UNI_MEMORY_NOTE(block,bytes); return block+1;\n'),
                       ('        block=(uni_domain_block *)(unsigned long)*link;\n'
                        '        if (block->size>=bytes) {\n',
                        '        block=(uni_domain_block *)(unsigned long)*link;\n'
                        '        if (block->size>=bytes && UNI_MEMORY_FITS(bytes)) {\n'),
                       ('UNI_RUNTIME_STORAGE uni_u64 uni_live_allocations UNI_RUNTIME_INIT(= 0);\n',
                        'UNI_RUNTIME_STORAGE uni_u64 uni_live_allocations UNI_RUNTIME_INIT(= 0);\n'
                        '#ifndef UNI_MEMORY_FITS\n'
                        '/* --memory-limit: live heap bytes, each block rounded to 16, bounded at\n'
                        '   allocation. Without the define these expand to nothing. */\n'
                        '#ifdef UNI_MEMORY_LIMIT\n'
                        'UNI_RUNTIME_STORAGE uni_u64 uni_live_bytes UNI_RUNTIME_INIT(= 0);\n'
                        '#define UNI_MEMORY_FITS(n) ((n)<=UNI_MEMORY_LIMIT-uni_live_bytes)\n'
                        '#define UNI_MEMORY_CHARGE(n) (uni_live_bytes+=(n))\n'
                        '#define UNI_MEMORY_REFUND(n) (uni_live_bytes-=(n))\n'
                        '/* A reused block may exceed its request, so a live block notes the bytes it\n'
                        '   was charged in its otherwise unused next field. */\n'
                        '#define UNI_MEMORY_NOTE(block,n) ((block)->next=(uni_u32)(n))\n'
                        '#define UNI_MEMORY_NOTED(block) ((uni_u64)(block)->next)\n'
                        '#else\n'
                        '#define UNI_MEMORY_FITS(n) 1\n'
                        '#define UNI_MEMORY_CHARGE(n) ((void)0)\n'
                        '#define UNI_MEMORY_REFUND(n) ((void)0)\n'
                        '#define UNI_MEMORY_NOTE(block,n) ((void)0)\n'
                        '#define UNI_MEMORY_NOTED(block) 0\n'
                        '#endif\n'
                        '#endif\n')],
 'c_runtime.h': [('#if !defined(UNI_THREADS) || defined(__wasm__)\n',
                  '/* Which allocation meets the limit depends on the order of all of them, so\n'
                  '   a limited build runs every task at its spawn. */\n'
                  '#if !defined(UNI_THREADS) || defined(__wasm__) || defined(UNI_MEMORY_LIMIT)\n'),
                 ('   growth neither copies nor faults in pages the input never reaches. Wasm\n'
                  '   memory only grows, so it keeps the small first slab. */\n'
                  '#ifdef __wasm__\n',
                  '   growth neither copies nor faults in pages the input never reaches. Wasm\n'
                  '   memory only grows, so it keeps the small first slab, and so does a\n'
                  '   --memory-limit build so every backend charges the same slab schedule. */\n'
                  '#if defined(__wasm__) || defined(UNI_MEMORY_LIMIT)\n'),
                 ('    uni_u64 *p=((uni_u64 *)ptr)-2;\n'
                  '    uni_alloc_profile_release(0,p[0]); free(p); UNI_COUNT_DOWN(uni_live_allocations);\n',
                  '    uni_u64 *p=((uni_u64 *)ptr)-2;\n'
                  '#ifdef UNI_ALLOC_PROFILE\n'
                  '    uni_alloc_profile_release(0,p[0]);\n'
                  '#endif\n'
                  '    UNI_MEMORY_REFUND((p[0]+15)&~15ULL); free(p); UNI_COUNT_DOWN(uni_live_allocations);\n'),
                 ('    if (!p) return 0;\n'
                  '    p[0]=bytes; UNI_COUNT_UP(uni_live_allocations); uni_alloc_profile_allocate(0,bytes);\n',
                  '    if (!p) return 0;\n'
                  '    p[0]=bytes; UNI_COUNT_UP(uni_live_allocations); UNI_MEMORY_CHARGE((bytes+15)&~15ULL);\n'
                  '#ifdef UNI_ALLOC_PROFILE\n'
                  '    uni_alloc_profile_allocate(0,bytes);\n'
                  '#endif\n'),
                 ('   subtract it; no other build contains this branch. */\n'
                  'static __attribute__((unused)) void *uni_allocate(uni_u64 bytes) {\n'
                  '    if (!bytes || bytes > UNI_ALLOCATION_LIMIT) return 0;\n',
                  '   subtract it; no other build contains this branch. */\n'
                  'static __attribute__((unused)) void *uni_allocate(uni_u64 bytes) {\n'
                  '    if (!bytes || bytes > UNI_ALLOCATION_LIMIT) return 0;\n'
                  '    if (!UNI_MEMORY_FITS((bytes+15)&~15ULL)) return 0;\n'),
                 ('#else\n'
                  '#ifdef UNI_ALLOC_PROFILE\n'
                  '/* The profiled build keeps the size in a 16-byte header so a release can\n'
                  '   subtract it; no other build contains this branch. */\n',
                  '#else\n'
                  '#if defined(UNI_ALLOC_PROFILE) || defined(UNI_MEMORY_LIMIT)\n'
                  '/* Profiled and memory-limited builds keep the size in a 16-byte header so a\n'
                  '   release can subtract it; no other build contains this branch. */\n'),
                 ('    if (block->free) uni_trap();\n    block->free=1; --uni_live_allocations;\n',
                  '    if (block->free) uni_trap();\n'
                  '    block->free=1; --uni_live_allocations; UNI_MEMORY_REFUND(UNI_MEMORY_NOTED(block));\n'),
                 ('    block->size=bytes; block->free=0; block->next=0;\n'
                  '    uni_heap_end=end; ++uni_live_allocations;\n',
                  '    block->size=bytes; block->free=0; block->next=0;\n'
                  '    uni_heap_end=end; ++uni_live_allocations; UNI_MEMORY_CHARGE(bytes); '
                  'UNI_MEMORY_NOTE(block,bytes);\n'),
                 ('        if (b->size >= bytes) { *link=b->next; b->next=0; b->free=0; '
                  '++uni_live_allocations; return b+1; }\n'
                  '        link=&b->next;\n    }\n',
                  '        if (b->size >= bytes) { *link=b->next; b->next=0; b->free=0; '
                  '++uni_live_allocations; return b+1; }\n'
                  '        link=&b->next;\n    }\n'
                  '    if (!UNI_MEMORY_FITS(bytes)) return 0;\n'),
                 ('        if (b->size >= bytes) { *link=b->next; b->next=0; b->free=0; '
                  '++uni_live_allocations; return b+1; }\n',
                  '        if (b->size >= bytes && UNI_MEMORY_FITS(bytes)) { *link=b->next; b->next=0; '
                  'b->free=0; ++uni_live_allocations; UNI_MEMORY_CHARGE(bytes); UNI_MEMORY_NOTE(b,bytes); '
                  'return b+1; }\n'),
                 ('UNI_RUNTIME_STORAGE uni_u64 uni_live_allocations UNI_RUNTIME_INIT(= 0);\n',
                  'UNI_RUNTIME_STORAGE uni_u64 uni_live_allocations UNI_RUNTIME_INIT(= 0);\n'
                  '#ifndef UNI_MEMORY_FITS\n'
                  '/* --memory-limit: live heap bytes, each block rounded to 16, bounded at\n'
                  '   allocation. Without the define these expand to nothing. */\n'
                  '#ifdef UNI_MEMORY_LIMIT\n'
                  'UNI_RUNTIME_STORAGE uni_u64 uni_live_bytes UNI_RUNTIME_INIT(= 0);\n'
                  '#define UNI_MEMORY_FITS(n) ((n)<=UNI_MEMORY_LIMIT-uni_live_bytes)\n'
                  '#define UNI_MEMORY_CHARGE(n) (uni_live_bytes+=(n))\n'
                  '#define UNI_MEMORY_REFUND(n) (uni_live_bytes-=(n))\n'
                  '/* A reused block may exceed its request, so a live block notes the bytes it\n'
                  '   was charged in its otherwise unused next field. */\n'
                  '#define UNI_MEMORY_NOTE(block,n) ((block)->next=(void *)(unsigned long)(n))\n'
                  '#define UNI_MEMORY_NOTED(block) ((uni_u64)(unsigned long)(block)->next)\n'
                  '#else\n'
                  '#define UNI_MEMORY_FITS(n) 1\n'
                  '#define UNI_MEMORY_CHARGE(n) ((void)0)\n'
                  '#define UNI_MEMORY_REFUND(n) ((void)0)\n'
                  '#define UNI_MEMORY_NOTE(block,n) ((void)0)\n'
                  '#define UNI_MEMORY_NOTED(block) 0\n'
                  '#endif\n'
                  '#endif\n')]}


def apply_memory_limit(name, text):
    """Return the runtime header text named name with live-byte accounting."""
    for old, new in EDITS[name]:
        if text.count(old) != 1:
            raise AssertionError(f"{name}: --memory-limit anchor must occur once: {old!r}")
        text = text.replace(old, new)
    return text
