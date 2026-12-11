/* Host file handles, emitted only for programs that call core.fs. A handle
   is the host's descriptor: an env import handle on Wasm, a file descriptor
   natively (HOST-ABI.md). */
#ifdef __wasm__
__attribute__((import_module("env"), import_name("file_open")))
extern int uni_host_file_open(const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("file_read")))
extern int uni_host_file_read(int, uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_write")))
extern int uni_host_file_write(int, const uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_close")))
extern int uni_host_file_close(int);
/* Status -2 from file_open: the host supplies no file system (HOST-ABI.md). */
static uni_str uni_file_open(const uni_u8 *path, uni_u64 length, int write, uni_i32 *file) {
    if (length>0xffffffffULL) return (uni_str){"file open failed",16};
    *file=uni_host_file_open(path,(uni_u32)length,write);
    if (*file==-2) return (uni_str){"files are not available",23};
    return *file>=0 ? (uni_str){0} : (uni_str){"file open failed",16};
}
static int uni_file_input(uni_i32 file, uni_u8 *data, uni_u32 capacity) { return uni_host_file_read(file,data,capacity); }
static int uni_file_output(uni_i32 file, const uni_u8 *data, uni_u64 count) {
    return count>0xffffffffULL || uni_host_file_write(file,data,(uni_u32)count);
}
static int uni_file_close(uni_i32 file) { return uni_host_file_close(file); }
#else
#include <errno.h>
#include <fcntl.h>
#ifdef _WIN32
#include <io.h>
#include <sys/stat.h>
#define UNI_OPEN_READ (_O_RDONLY|_O_BINARY)
#define UNI_OPEN_WRITE (_O_WRONLY|_O_CREAT|_O_TRUNC|_O_BINARY)
#define uni_sys_open(name, flags) _open(name, flags, _S_IREAD|_S_IWRITE)
#define uni_sys_read _read
#define uni_sys_write _write
#define uni_sys_close _close
#else
#include <unistd.h>
#ifdef O_CLOEXEC
#define UNI_OPEN_CLOEXEC O_CLOEXEC
#else
#define UNI_OPEN_CLOEXEC 0
#endif
#define UNI_OPEN_READ (O_RDONLY|UNI_OPEN_CLOEXEC)
#define UNI_OPEN_WRITE (O_WRONLY|O_CREAT|O_TRUNC|UNI_OPEN_CLOEXEC)
#define uni_sys_open(name, flags) open(name, flags, 0666)
#define uni_sys_read read
#define uni_sys_write write
#define uni_sys_close close
#endif
static uni_str uni_file_open(const uni_u8 *path, uni_u64 length, int write, uni_i32 *file) {
    const uni_str failed={"file open failed",16};
    char *name=malloc(length+1);
    if (!name) return failed;
    for (uni_u64 i=0;i<length;++i) { if (!path[i]) { free(name); return failed; } name[i]=(char)path[i]; }
    name[length]=0;
    int handle;
    do handle=uni_sys_open(name,write ? UNI_OPEN_WRITE : UNI_OPEN_READ); while (handle<0 && errno==EINTR);
    free(name);
    *file=handle;
    return handle>=0 ? (uni_str){0} : failed;
}
/* One read of at most capacity bytes: a count, 0 at end of file, -1 on failure. */
static int uni_file_input(uni_i32 file, uni_u8 *data, uni_u32 capacity) {
    if (capacity>0x40000000u) capacity=0x40000000u;
    long count;
    do count=(long)uni_sys_read(file,data,capacity); while (count<0 && errno==EINTR);
    return count<0 ? -1 : (int)count;
}
/* Every byte or failure: short writes continue. */
static int uni_file_output(uni_i32 file, const uni_u8 *data, uni_u64 count) {
    while (count) {
        unsigned chunk=count>0x40000000u ? 0x40000000u : (unsigned)count;
        long wrote=(long)uni_sys_write(file,data,chunk);
        if (wrote<0 && errno==EINTR) continue;
        if (wrote<=0) return 1;
        data+=wrote; count-=(uni_u64)wrote;
    }
    return 0;
}
static int uni_file_close(uni_i32 file) { return uni_sys_close(file)!=0; }
#endif
static uni_str uni_file_read_some(uni_i32 file, uni_u8 *data, uni_u64 capacity, uni_u64 *count) {
    int got=uni_file_input(file,data,capacity>0xffffffffULL ? 0xffffffffu : (uni_u32)capacity);
    if (got<0) { *count=0; return (uni_str){"input read failed",17}; }
    if ((uni_u64)got>capacity) uni_trap();
    *count=(uni_u64)got;
    return (uni_str){0};
}
static uni_str uni_file_write_all(uni_i32 file, const uni_u8 *data, uni_u64 count) {
    return uni_file_output(file,data,count) ? (uni_str){"file write failed",17} : (uni_str){0};
}
static uni_str uni_file_close_status(uni_i32 file) {
    return uni_file_close(file) ? (uni_str){"file close failed",17} : (uni_str){0};
}
static uni_str uni_read_open_file(uni_i32 file, uni_u8 **out, uni_u64 *length) {
#define UNI_FILE_READ(data, capacity) uni_file_input(file, data, capacity)
    UNI_READ_ALL_BODY(UNI_FILE_READ)
#undef UNI_FILE_READ
}
#ifdef UNI_READ_ARENA_BODY
static uni_str uni_read_open_file_arena(uni_i32 file, uni_u64 authority, uni_u8 **out, uni_u64 *length) {
#define UNI_FILE_READ(data, capacity) uni_file_input(file, data, capacity)
    UNI_READ_ARENA_BODY(UNI_FILE_READ)
#undef UNI_FILE_READ
}
/* The rest of an open file into the caller's allocator. */
static uni_str uni_read_file_from(uni_u64 authority, uni_i32 file, uni_u8 **out, uni_u64 *length) {
    *out=0; *length=0;
    if (!authority) return uni_read_open_file(file,out,length);
#ifdef UNI_NATIVE_AUTHORITY
    if (UNI_NATIVE_AUTHORITY(authority))
        return uni_read_copy_to_provider(authority,uni_read_open_file(file,out,length),out,length);
#endif
    return uni_read_open_file_arena(file,authority,out,length);
}
#endif
