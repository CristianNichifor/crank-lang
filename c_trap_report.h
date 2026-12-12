/* Debug builds only: a failed check names its trap code and Crank source line
   before the abort. backend.py inserts this after uni_trap; release builds
   never contain it. Clang Wasm shares the C text but drops the sites. */
#ifdef __wasm__
#define UNI_AT(site)
#define UNI_SITE_PARAMETER
#define uni_trap_at(code, message, site) uni_trap()
#define uni_trap_index(index, length, site) uni_trap()
#else
#define UNI_AT(site) , site
#define UNI_SITE_PARAMETER , const char *uni_site
static __attribute__((unused, noinline, cold, noreturn)) void uni_trap_at(const char *code, const char *message, const char *site) {
    fflush(stdout);
    fprintf(stderr, "%s: error[%s]: %s\n", site, code, message);
    fflush(stderr);
    __builtin_trap();
}
static __attribute__((unused, noinline, cold, noreturn)) void uni_trap_index(uni_i64 index, uni_u64 length, const char *site) {
    char message[80];
    snprintf(message, sizeof message, "Index %lld is outside 0..%lld", (long long)index, (long long)length - 1);
    uni_trap_at("R004", message, site);
}
#endif
