/* Private worker ABI. Slot numbers are indices in the launcher's grant table. */
__attribute__((import_module("env"), import_name("net_grant_claim")))
extern int uni_net_grant_claim(int);
__attribute__((import_module("env"), import_name("net_grant_close")))
extern int uni_net_grant_close(int);
__attribute__((import_module("env"), import_name("net_grant_wait")))
extern int uni_net_grant_wait(int, int);
__attribute__((import_module("env"), import_name("net_grant_read")))
extern int uni_worker_grant_read(int, uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("net_grant_write")))
extern int uni_worker_grant_write(int, const uni_u8 *, uni_u32);
static __attribute__((unused)) int uni_net_grant_read(int slot, uni_u8 *data, uni_u64 len) {
    return uni_worker_grant_read(slot, data, len > 65536 ? 65536 : (uni_u32)len);
}
static __attribute__((unused)) int uni_net_grant_write(int slot, const uni_u8 *data, uni_u64 len) {
    return uni_worker_grant_write(slot, data, len > 65536 ? 65536 : (uni_u32)len);
}
