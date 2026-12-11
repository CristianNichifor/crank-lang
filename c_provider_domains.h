/* Native-provider-enabled routing only. The builtin domain runtime has private
   uni_builtin_* dispatch names in this emission; provider-free emission does
   not include this adapter. Header tags route readable live allocations only. */
#ifdef UNI_FREESTANDING
/* The provider runtime needs libc and traps on a broken contract, so the
   compiler rejects providers in freestanding builds (E212, kernel target
   E721); this stops any emission that bypasses that check. */
#error "E721: native allocator providers are hosted and cannot enter a freestanding object"
#endif
#define UNI_NATIVE_AUTHORITY(authority) (uni_provider_kind(authority) == UNI_PROVIDER_KIND_NATIVE)
UNI_RUNTIME_STORAGE uni_provider_runtime uni_native_provider_runtime;
static __attribute__((unused)) uni_u64 uni_allocation_authority(const void *payload) {
    if (!payload) return 0;
    uni_domain_block header;
    memcpy(&header, (const unsigned char *)payload-16, sizeof(header));
    if (header.next == 1) return uni_provider_allocation_authority(payload);
    if (header.next != 0 || (header.state & 1)) uni_trap();
    return header.state >> 1;
}
static __attribute__((unused)) void *uni_allocate_from(uni_u64 authority, uni_u64 bytes) {
    uni_provider_entry_guard(&uni_native_provider_runtime);
    if (uni_provider_kind(authority) == UNI_PROVIDER_KIND_NATIVE)
        return uni_provider_allocate(&uni_native_provider_runtime, authority, bytes, 0);
    return uni_builtin_allocate_from(authority, bytes);
}
static __attribute__((unused)) void *uni_allocate_like(void *original, uni_u64 bytes) {
    return uni_allocate_from(uni_allocation_authority(original), bytes);
}
static __attribute__((unused)) void uni_release(void *payload) {
    uni_provider_entry_guard(&uni_native_provider_runtime);
    if (payload) {
        uni_domain_block header;
        memcpy(&header, (const unsigned char *)payload-16, sizeof(header));
        if (header.next == 1) {
            uni_provider_release(&uni_native_provider_runtime, payload);
            return;
        }
        if (header.next != 0) uni_trap();
    }
    uni_builtin_release(payload);
}
/* The provider runtime holds the foreign call depth (INTEROP-DESIGN A.3). */
#define uni_foreign_depth (uni_native_provider_runtime.foreign_active)
