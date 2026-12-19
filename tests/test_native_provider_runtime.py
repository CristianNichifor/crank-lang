"""Standalone native provider primitives. No compiler/frontend integration."""
import os
import resource
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = r'''
#include "c_provider_runtime.h"
#include <assert.h>
#include <stdio.h>
static uni_provider_runtime runtime;
static unsigned opens, allocations, releases, closes, fail_open, fail_alloc, reenter;
static size_t last_bytes;
static uint64_t authority;
static unsigned char pool[1024] __attribute__((aligned(16)));
static void enter(unsigned callback) {
    assert(runtime.provider_active);
    if (reenter == callback) uni_provider_entry_guard(&runtime);
}
static int provider_open(void **out) {
    enter(1); ++opens;
    assert(*out == NULL);
    assert(runtime.slots[0].phase == UNI_PROVIDER_RESERVED || opens > 1);
    *out = NULL; /* successful null state is intentional */
    return fail_open;
}
static void *provider_allocate(void *state, size_t bytes, size_t alignment) {
    enter(2); assert(!state && alignment == 16 && bytes >= 16 && !(bytes & 15));
    ++allocations; last_bytes = bytes;
    if (fail_alloc) return NULL;
    void *base = aligned_alloc(alignment, bytes);
    assert(base); memset(base, 0xa5, bytes); return base;
}
static void provider_release(void *state, void *base, size_t bytes, size_t alignment) {
    enter(3); assert(!state && alignment == 16 && bytes == ((uni_provider_block *)base)->size+16);
    assert(((uni_provider_block *)base)->state & 1);
    ++releases; last_bytes = bytes;
    free(base); /* ASan catches even a single runtime header read after this */
}
static void provider_close(void *state) {
    enter(4); assert(!state && runtime.live_allocations == 0 && authority == 0); ++closes;
}
static const uni_allocator_provider_v1 provider = {
    1, sizeof(uni_allocator_provider_v1), provider_open, provider_allocate, provider_release, provider_close
};
static void *pool_allocate(void *state, size_t bytes, size_t alignment) {
    enter(2); assert(!state && bytes <= sizeof(pool) && alignment == 16); return pool;
}
static void *misaligned_allocate(void *state, size_t bytes, size_t alignment) {
    (void)state; (void)bytes; (void)alignment; return pool+1;
}
static void pool_release(void *state, void *base, size_t bytes, size_t alignment) {
    enter(3); assert(!state && base == pool && bytes == 48 && alignment == 16); ++releases;
}
typedef struct { unsigned live, requests, released, pending_two; size_t max_bytes; } context;
static context *original_state;
static unsigned context_frees;
static int context_open(void **out) {
    enter(1); assert(!*out && !original_state);
    original_state=calloc(1,sizeof(context)); assert(original_state);
    original_state->max_bytes=48; *out=original_state; return 0;
}
static void *context_allocate(void *state, size_t bytes, size_t alignment) {
    enter(2); context *ctx=state;
    assert(ctx == original_state && alignment == 16);
    assert(runtime.live_allocations == ctx->live);
    ++ctx->requests;
    if (bytes > ctx->max_bytes) return NULL;
    void *base=aligned_alloc(alignment,bytes); assert(base); ++ctx->live; return base;
}
static void context_release(void *state, void *base, size_t bytes, size_t alignment) {
    enter(3); context *ctx=state;
    assert(ctx == original_state && alignment == 16);
    assert(bytes == ((uni_provider_block *)base)->size+16);
    assert(runtime.live_allocations == ctx->live && ctx->live > 0);
    if (ctx->live == 2) ++ctx->pending_two;
    --ctx->live; ++ctx->released; free(base);
}
static void context_close(void *state) {
    enter(4); context *ctx=state;
    assert(ctx == original_state && !ctx->live && !runtime.live_allocations && !authority);
    assert(ctx->released == 2 && ctx->pending_two == 1 && ctx->requests == 3);
    free(ctx); original_state=NULL; ++context_frees;
}
static void nonnull_context(void) {
    const uni_allocator_provider_v1 contextual = {
        1, sizeof(uni_allocator_provider_v1), context_open, context_allocate, context_release, context_close
    };
    authority=uni_provider_open(&runtime,&contextual);
    assert(original_state && runtime.slots[0].state == original_state);
    void *owner=uni_provider_allocate(&runtime,authority,7,7);
    memset(owner,0x71,7); void *previous=owner;
    unsigned requests=original_state->requests;
    assert(!uni_provider_grow(&runtime,&owner,UNI_PROVIDER_ALLOCATION_LIMIT+1,7));
    assert(original_state->requests == requests && owner == previous && runtime.live_allocations == 1);
    assert(!uni_provider_grow(&runtime,&owner,49,7));
    assert(owner == previous && original_state->live == 1 && runtime.live_allocations == 1);
    for (unsigned i=0;i<7;++i) assert(((unsigned char *)owner)[i] == 0x71);
    /* The caller retries its exact logical minimum in the original provider. */
    assert(uni_provider_grow(&runtime,&owner,17,7));
    assert(owner != previous && uni_provider_allocation_authority(owner) == authority);
    for (unsigned i=0;i<7;++i) assert(((unsigned char *)owner)[i] == 0x71);
    uni_provider_release(&runtime,owner); uni_provider_close(&runtime,&authority);
    uni_provider_close(&runtime,&authority); assert(context_frees == 1 && !original_state);
}
static void success(void) {
    fail_open = 1;
    assert(!uni_provider_open(&runtime, &provider));
    assert(opens == 1 && closes == 0 && runtime.slots[0].generation == 1);
    assert(runtime.slots[0].phase == UNI_PROVIDER_FREE && !runtime.slots[0].descriptor);
    fail_open = 0;
    authority = uni_provider_open(&runtime, &provider);
    assert((uint32_t)authority == 33 && runtime.slots[0].state == NULL);
    assert(uni_provider_kind(0) == UNI_PROVIDER_KIND_SYSTEM);
    assert(uni_provider_kind((uint32_t)authority) == UNI_PROVIDER_KIND_ARENA);
    assert(uni_provider_kind(authority) == UNI_PROVIDER_KIND_NATIVE);
    void *owner = uni_provider_allocate(&runtime, authority, 0, 0);
    assert(owner && last_bytes == 16 && runtime.live_allocations == 1);
    assert(uni_provider_allocation_authority(owner) == authority);
    assert(uni_provider_grow(&runtime, &owner, 7, 0));
    memset(owner, 0x37, 7);
    void *previous = owner;
    fail_alloc = 1;
    assert(!uni_provider_grow(&runtime, &owner, 49, 7));
    assert(owner == previous && releases == 1 && runtime.live_allocations == 1 && runtime.slots[0].live == 1);
    for (unsigned i=0; i<7; ++i) assert(((unsigned char *)owner)[i] == 0x37);
    assert(!uni_provider_allocate(&runtime, authority, 1, 0));
    assert(!uni_provider_allocate(&runtime, authority, UNI_PROVIDER_ALLOCATION_LIMIT, 0));
    assert(last_bytes == UNI_PROVIDER_ALLOCATION_LIMIT+16);
    fail_alloc = 0;
    assert(uni_provider_grow(&runtime, &owner, 49, 7) && last_bytes == 32 && releases == 2);
    for (unsigned i=0; i<7; ++i) assert(((unsigned char *)owner)[i] == 0x37);
    assert(runtime.live_allocations == 1 && uni_provider_allocation_authority(owner) == authority);
    uni_provider_release(&runtime, owner); assert(last_bytes == 80);
    owner = uni_provider_allocate(&runtime, authority, 19, 9);
    assert(last_bytes == 48);
    for (unsigned i=0; i<19; ++i) assert(((unsigned char *)owner)[i] == (i<9 ? 0 : 0xa5));
    unsigned before = allocations;
    assert(!uni_provider_allocate(&runtime, authority, UINT64_MAX, 0));
    assert(!uni_provider_allocate(&runtime, authority, UNI_PROVIDER_ALLOCATION_LIMIT+1, 0));
    assert(allocations == before);
    uni_provider_release(&runtime, owner); uni_provider_close(&runtime, &authority);
    assert(closes == 1 && releases == 4 && runtime.live_allocations == 0);
    uni_provider_close(&runtime, &authority); assert(closes == 1);
    uni_allocator_provider_v1 custom = provider;
    custom.allocate = pool_allocate; custom.release = pool_release;
    authority = uni_provider_open(&runtime, &custom);
    owner = uni_provider_allocate(&runtime, authority, 19, 19);
    assert(owner == pool+16); uni_provider_release(&runtime, owner);
    uni_provider_close(&runtime, &authority);
    assert(closes == 2 && releases == 5);
    uint64_t owners[8];
    for (unsigned i=0; i<8; ++i) assert((owners[i] = uni_provider_open(&runtime, &provider)));
    before = opens;
    assert(!uni_provider_open(&runtime, &provider) && before == opens);
    for (unsigned i=0; i<8; ++i) {
        authority=owners[i]; uni_provider_close(&runtime, &authority);
    }
    assert(closes == 10);
}
static void wrap(void) {
    uint64_t held = uni_provider_open(&runtime, &provider);
    runtime.slots[1].generation = UNI_PROVIDER_GENERATION_MAX-1;
    authority = uni_provider_open(&runtime, &provider);
    uint64_t last = authority;
    assert((authority & 15) == 2 && (uint32_t)authority >> 4 == UNI_PROVIDER_GENERATION_MAX);
    uni_provider_close(&runtime, &authority);
    fail_open = 1; assert(!uni_provider_open(&runtime, &provider));
    assert(runtime.slots[1].phase == UNI_PROVIDER_FREE && runtime.slots[1].generation == 1);
    fail_open = 0;
    authority = uni_provider_open(&runtime, &provider);
    assert((uint32_t)authority == (2 << 4 | 2) && authority != last);
    uni_provider_close(&runtime, &authority);
    assert(runtime.slots[0].phase == UNI_PROVIDER_OPEN); uni_provider_close(&runtime, &held);
}
int main(int argc, char **argv) {
    if (argc == 1) { success(); nonnull_context(); return 0; }
    const char *test = argv[1];
    if (!strcmp(test,"wrap")) { wrap(); return 0; }
    uni_allocator_provider_v1 bad = provider;
    if (!strcmp(test,"version")) { bad.abi_version=2; uni_provider_open(&runtime,&bad); }
    if (!strcmp(test,"size")) { bad.struct_size--; uni_provider_open(&runtime,&bad); }
    if (!strcmp(test,"callback")) { bad.release=NULL; uni_provider_open(&runtime,&bad); }
    if (!strcmp(test,"status")) { fail_open=2; uni_provider_open(&runtime,&provider); }
    if (!strcmp(test,"reopen")) reenter=1;
    if (!strcmp(test,"misaligned")) {
        bad.allocate=misaligned_allocate;
        authority=uni_provider_open(&runtime,&bad);
        uni_provider_allocate(&runtime,authority,1,0);
    }
    if (!strcmp(test,"double")) {
        bad.allocate=pool_allocate; bad.release=pool_release;
        authority=uni_provider_open(&runtime,&bad);
        void *retained=uni_provider_allocate(&runtime,authority,19,0);
        uni_provider_release(&runtime,retained);
        uni_provider_release(&runtime,retained);
    }
    authority=uni_provider_open(&runtime,&provider);
    if (!strcmp(test,"realloc")) reenter=2;
    void *owner=uni_provider_allocate(&runtime,authority,7,0);
    if (!strcmp(test,"underflow")) { runtime.slots[0].live=0; uni_provider_release(&runtime,owner); }
    if (!strcmp(test,"initialized")) uni_provider_allocate(&runtime,authority,1,2);
    if (!strcmp(test,"liveclose")) uni_provider_close(&runtime,&authority);
    if (!strcmp(test,"arena")) uni_provider_allocate(&runtime,(uint32_t)authority,1,0);
    if (!strcmp(test,"malformed")) uni_provider_allocate(&runtime,authority | (UINT64_C(1)<<40),1,0);
    if (!strcmp(test,"foreign")) { runtime.foreign_active=1; uni_provider_entry_guard(&runtime); }
    if (!strcmp(test,"rerelease")) reenter=3;
    uni_provider_release(&runtime,owner);
    if (!strcmp(test,"reclose")) reenter=4;
    uint64_t stale=authority;
    uni_provider_close(&runtime,&authority);
    if (!strcmp(test,"stale")) {
        authority=uni_provider_open(&runtime,&provider);
        uni_provider_allocate(&runtime,stale,1,0);
    }
    return 99;
}
'''


class NativeProviderRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiler = shutil.which("clang") or shutil.which("cc")
        if not cls.compiler:
            raise unittest.SkipTest("native C compiler unavailable")
        cls.temp = tempfile.TemporaryDirectory()
        cls.source = Path(cls.temp.name) / "fixture.c"
        cls.source.write_text(FIXTURE)
        cls.binary = cls.build("fixture", [])

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @classmethod
    def build(cls, name, flags):
        binary = Path(cls.temp.name) / name
        result = subprocess.run([cls.compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT / 'runtime/c'),
                                 *flags, str(cls.source), "-o", str(binary)], capture_output=True, text=True)
        if result.returncode:
            raise AssertionError(result.stderr)
        return binary

    def test_native_storage_atomicity_metadata_and_lifecycle(self):
        subprocess.run([str(self.binary)], check=True)
        subprocess.run([str(self.binary), "wrap"], check=True)

    def test_contract_violations_trap(self):
        for case in ("version", "size", "callback", "status", "reopen", "realloc", "rerelease",
                     "reclose", "liveclose", "arena", "malformed", "foreign", "stale",
                     "misaligned", "double", "underflow", "initialized"):
            with self.subTest(case=case):
                result = subprocess.run([str(self.binary), case], capture_output=True,
                                        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))
                self.assertEqual(result.returncode, -6, result.stderr.decode())

    def test_native_sanitizers(self):
        binary = self.build("sanitized", ["-fsanitize=address,undefined", "-fno-omit-frame-pointer", "-g"])
        env = dict(os.environ, ASAN_OPTIONS="detect_leaks=1:abort_on_error=1",
                   UBSAN_OPTIONS="halt_on_error=1")
        for args in ([], ["wrap"]):
            result = subprocess.run([str(binary), *args], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
