/* Host file handles, emitted only for programs that call core.fs. A handle
   is the host's descriptor: an env import handle on Wasm, a file descriptor
   natively. Each call answers with the host's status; core.fs names the cause
   behind a negative one (HOST-ABI.md). */
#define UNI_FILE_FAILED (-1)
#define UNI_FILE_UNAVAILABLE (-2)
#define UNI_FILE_LINK (-3)
#define UNI_FILE_NOT_FOUND (-4)
#define UNI_FILE_DENIED (-5)
#define UNI_FILE_EXISTS (-6)
#define UNI_FILE_DIRECTORY (-7)
#define UNI_FILE_NOT_DIRECTORY (-8)
#define UNI_FILE_NOT_REGULAR (-9)
#define UNI_FILE_INVALID_PATH (-10)
#define UNI_FILE_NOT_EMPTY (-11)
#define UNI_FILE_NOT_GRANTED (-12) /* --wasi alone */
#define UNI_FILE_NO_SYNC (-13) /* Requested sync operation unavailable. */
#ifdef __wasm__
__attribute__((import_module("env"), import_name("path_open")))
extern int uni_host_path_open(const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("file_read")))
extern int uni_host_file_read(int, uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_write")))
extern int uni_host_file_write(int, const uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_close")))
extern int uni_host_file_close(int);
__attribute__((import_module("env"), import_name("file_sync")))
extern int uni_host_file_sync(int);
__attribute__((import_module("env"), import_name("file_modified_ns")))
extern int uni_host_file_modified_ns(int, uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_size")))
extern uni_i64 uni_host_file_size(int);
__attribute__((import_module("env"), import_name("file_kind")))
extern int uni_host_file_kind(int);
__attribute__((import_module("env"), import_name("file_truncate")))
extern int uni_host_file_truncate(int, uni_u64);
#ifdef UNI_FILE_AT
__attribute__((import_module("env"), import_name("file_read_at")))
extern int uni_host_file_read_at(int, uni_u8 *, uni_u32, uni_u64);
#endif
static int uni_path_open(const uni_u8 *path, uni_u64 length, int directory) {
    return length>0xffffffffULL ? UNI_FILE_INVALID_PATH : uni_host_path_open(path,(uni_u32)length,directory);
}
static int uni_file_input(uni_i32 file, uni_u8 *data, uni_u32 capacity) { return uni_host_file_read(file,data,capacity); }
#ifdef UNI_FILE_AT
static int uni_file_input_at(uni_i32 file, uni_u8 *data, uni_u32 capacity, uni_u64 at) { return uni_host_file_read_at(file,data,capacity,at); }
#endif
static int uni_file_output(uni_i32 file, const uni_u8 *data, uni_u64 count) {
    return count>0xffffffffULL || uni_host_file_write(file,data,(uni_u32)count);
}
static int uni_file_close(uni_i32 file) { return uni_host_file_close(file); }
static int uni_file_sync(uni_i32 file) { return uni_host_file_sync(file); }
static int uni_file_modified(uni_i32 file, uni_u8 *out, uni_u64 capacity) {
    return capacity<8 ? UNI_FILE_FAILED : uni_host_file_modified_ns(file,out,8);
}
static uni_i64 uni_file_size(uni_i32 file) { return uni_host_file_size(file); }
static int uni_file_kind(uni_i32 file) { return uni_host_file_kind(file); }
static int uni_file_truncate(uni_i32 file, uni_u64 size) { return uni_host_file_truncate(file,size); }
#else
#include <errno.h>
#include <fcntl.h>
#ifdef _WIN32
#include <io.h>
#include <share.h>
#include <stdint.h>
#include <sys/stat.h>
#define UNI_OPEN_READ (_O_RDONLY|_O_BINARY)
#define UNI_OPEN_DIRECTORY UNI_OPEN_READ
/* Declare kernel32 calls without introducing windows.h macros. */
__declspec(dllimport) unsigned long __stdcall GetFileAttributesW(const wchar_t *);
struct _SECURITY_ATTRIBUTES;
__declspec(dllimport) void *__stdcall CreateFileW(const wchar_t *,unsigned long,unsigned long,
    struct _SECURITY_ATTRIBUTES *,unsigned long,unsigned long,void *);
__declspec(dllimport) void *__stdcall ReOpenFile(void *,unsigned long,unsigned long,unsigned long);
__declspec(dllimport) unsigned long __stdcall GetLastError(void);
__declspec(dllimport) int __stdcall CloseHandle(void *);
static int uni_win_file_failure(unsigned long cause) {
    switch (cause) {
    case 2: case 3: return UNI_FILE_NOT_FOUND; /* FILE_NOT_FOUND, PATH_NOT_FOUND */
    case 5: case 19: case 32: return UNI_FILE_DENIED; /* ACCESS_DENIED, WRITE_PROTECT, SHARING_VIOLATION */
    case 80: case 183: return UNI_FILE_EXISTS; /* FILE_EXISTS, ALREADY_EXISTS */
    case 123: case 161: case 206: return UNI_FILE_INVALID_PATH; /* INVALID_NAME, BAD_PATHNAME, FILENAME_EXCED_RANGE */
    case 145: return UNI_FILE_NOT_EMPTY; /* DIR_NOT_EMPTY */
    case 267: return UNI_FILE_NOT_DIRECTORY; /* DIRECTORY */
    case 1920: case 1921: return UNI_FILE_LINK; /* CANT_ACCESS_FILE, CANT_RESOLVE_FILENAME */
    default: return UNI_FILE_FAILED;
    }
}
static int uni_win_file_descriptor(void *handle, int flags) {
    int file=_open_osfhandle((intptr_t)handle,flags|_O_BINARY|_O_NOINHERIT);
    if (file<0) { CloseHandle(handle); return UNI_FILE_FAILED; }
    return file;
}

__declspec(dllimport) int __stdcall MultiByteToWideChar(unsigned int,unsigned long,const char *,int,wchar_t *,int);
static int uni_sys_open(const wchar_t *name, int flags) {
    int handle;
    int cause = _wsopen_s(&handle, name, flags, _SH_DENYNO, 0);
    if (cause) { errno = cause; return -1; }
    return handle;
}
#define uni_sys_sync _commit
#define uni_sys_read _read
#define uni_sys_write _write
#define uni_sys_close _close
#else
#include <sys/stat.h>
#include <unistd.h>
#ifdef O_CLOEXEC
#define UNI_OPEN_CLOEXEC O_CLOEXEC
#else
#define UNI_OPEN_CLOEXEC 0
#endif
#define UNI_OPEN_READ (O_RDONLY|UNI_OPEN_CLOEXEC)
#define UNI_OPEN_DIRECTORY (UNI_OPEN_READ|O_DIRECTORY)
#define uni_sys_open open
#ifdef F_FULLFSYNC /* Darwin: fsync leaves the bytes in the cache of the disk */
#define uni_sys_sync(file) (fcntl(file,F_FULLFSYNC) ? fsync(file) : 0)
#else
#define uni_sys_sync fsync
#endif
#define uni_sys_read read
#define uni_sys_write write
#define uni_sys_close close
static int uni_file_stat(int handle, struct stat *info) {
    int failed;
    do failed=fstat(handle,info); while (failed && errno==EINTR);
    return failed;
}
#endif
/* In a process started with a standard stream closed, the first file opened would
   get its descriptor, and print would write into that file. */
static int uni_file_above(int handle) {
#ifndef _WIN32
    if (handle>=0 && handle<=2) {
        int moved=fcntl(handle,F_DUPFD_CLOEXEC,3), cause=errno;
        close(handle); errno=cause;
        return moved;
    }
#endif
    return handle;
}
/* The status for a failed call that opens or changes a name; the same table as os_dirs.py and wasm-node-files.mjs. */
static int uni_file_failure(int cause) {
    switch (cause) {
    case ENOENT: return UNI_FILE_NOT_FOUND;
    case EACCES: case EPERM: case EROFS: return UNI_FILE_DENIED;
    case EEXIST: return UNI_FILE_EXISTS;
    case EISDIR: return UNI_FILE_DIRECTORY;
    case ENOTDIR: return UNI_FILE_NOT_DIRECTORY;
    case ENXIO: return UNI_FILE_NOT_REGULAR;
    case ENAMETOOLONG: return UNI_FILE_INVALID_PATH;
    case ENOTEMPTY: return UNI_FILE_NOT_EMPTY;
#ifdef ELOOP
    case ELOOP: return UNI_FILE_LINK;
#endif
    default: return UNI_FILE_FAILED;
    }
}
/* What the path of the host names, for reading. open(2) takes a directory as a
   file, so that is refused here. */
static int uni_path_open(const uni_u8 *path, uni_u64 length, int directory) {
#ifdef _WIN32
    /* CP_UTF8 and MB_ERR_INVALID_CHARS. Never resolve a lossy substitute
       or let the active Windows code page select a different file. */
    if (!length) return UNI_FILE_NOT_FOUND;
    if (length>0x7fffffffULL || length>=SIZE_MAX/sizeof(wchar_t)) return UNI_FILE_INVALID_PATH;
    wchar_t *name=malloc((length+1)*sizeof(wchar_t));
    if (!name) return UNI_FILE_FAILED;
    /* Each UTF-16 code unit needs at least one UTF-8 input byte. */
    int count=MultiByteToWideChar(65001,8,(const char *)path,(int)length,name,(int)length);
    if (!count) { free(name); return UNI_FILE_INVALID_PATH; }
    for (int i=0;i<count;++i) if (!name[i]) { free(name); return UNI_FILE_INVALID_PATH; }
    name[count]=0;
    if (directory) {
        /* Open an arbitrary host path, following links. FILE_FLAG_BACKUP_SEMANTICS
           allows directory handles. FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES. */
        void *opened=CreateFileW(name,0xA1,3,NULL,3,0x02000000,NULL);
        unsigned long cause=GetLastError();
        if (opened==(void *)(intptr_t)-1) {
            unsigned long attributes=GetFileAttributesW(name);
            free(name);
            return attributes!=0xffffffffUL && !(attributes&0x10UL)
                ? UNI_FILE_NOT_DIRECTORY : uni_win_file_failure(cause);
        }
        free(name);
        int descriptor=uni_win_file_descriptor(opened,_O_RDONLY);
        if (descriptor<0) return descriptor;
        struct _stat64 info;
        if (_fstat64(descriptor,&info)) { _close(descriptor); return UNI_FILE_FAILED; }
        if (!(info.st_mode&_S_IFDIR)) { _close(descriptor); return UNI_FILE_NOT_DIRECTORY; }
        return descriptor;
    }
#else
    char *name=malloc(length+1);
    if (!name) return UNI_FILE_FAILED;
    for (uni_u64 i=0;i<length;++i) { if (!path[i]) { free(name); return UNI_FILE_INVALID_PATH; } name[i]=(char)path[i]; }
    name[length]=0;
#endif
    int handle;
    do handle=uni_sys_open(name,directory ? UNI_OPEN_DIRECTORY : UNI_OPEN_READ); while (handle<0 && errno==EINTR);
    handle=uni_file_above(handle);
    int cause=errno;
#ifdef _WIN32
    /* The CRT refuses directories with EACCES. Refine the error only when
       the name still identifies a directory. Never retry the open. */
    if (handle<0 && !directory && (cause==EACCES || cause==EPERM)) {
        unsigned long attributes=GetFileAttributesW(name);
        if (attributes!=0xffffffffUL && (attributes&0x10UL)) cause=EISDIR;
    }
    /* ERROR_PATH_NOT_FOUND also covers a regular file in place of the
       parent directory. Only inspect the parent after an unsuccessful open. */
    if (handle<0 && cause==ENOENT) {
        int i=count;
        while (i && name[i-1]!=L'/' && name[i-1]!=L'\\') --i;
        while (i && (name[i-1]==L'/' || name[i-1]==L'\\')) --i;
        if (i && name[i-1]!=L':') {
            name[i]=0;
            unsigned long attributes=GetFileAttributesW(name);
            if (attributes!=0xffffffffUL && !(attributes&0x10UL)) cause=ENOTDIR;
        }
    }
#endif
    free(name);
    if (handle<0) return uni_file_failure(cause);
#ifndef _WIN32
    struct stat info;
    if (!directory) {
        int failed=uni_file_stat(handle,&info);
        if (failed || S_ISDIR(info.st_mode)) {
            close(handle);
            return failed ? UNI_FILE_FAILED : UNI_FILE_DIRECTORY;
        }
    }
#endif
    return handle;
}
/* One read of at most capacity bytes: a count, 0 at end of file, -1 on failure. */
static int uni_file_input(uni_i32 file, uni_u8 *data, uni_u32 capacity) {
    if (capacity>0x40000000u) capacity=0x40000000u;
    long count;
    do count=(long)uni_sys_read(file,data,capacity); while (count<0 && errno==EINTR);
    return count<0 ? -1 : (int)count;
}
#if defined(_WIN32) && defined(_MSC_VER)
/* The CRT invokes its invalid-parameter handler for a closed descriptor.
   Suppress that only around descriptor lookup on this thread, so the call returns EBADF. */
static void uni_kind_invalid_parameter(const wchar_t *expression, const wchar_t *function,
                                       const wchar_t *file, unsigned line, uintptr_t reserved) {
    (void)expression; (void)function; (void)file; (void)line; (void)reserved;
}
#endif
#ifdef UNI_FILE_AT
/* The same from a position, which leaves that of uni_file_input alone. */
static int uni_file_input_at(uni_i32 file, uni_u8 *data, uni_u32 capacity, uni_u64 at) {
    if (at>>63) return -1;
    if (capacity>0x40000000u) capacity=0x40000000u;
#ifdef _WIN32
    if (file<0) return -1;
#ifdef _MSC_VER
    _invalid_parameter_handler previous=_set_thread_local_invalid_parameter_handler(uni_kind_invalid_parameter);
#endif
    intptr_t raw=_get_osfhandle(file);
#ifdef _MSC_VER
    _set_thread_local_invalid_parameter_handler(previous);
#endif
    if (raw==-1 || raw==-2 || GetFileType((HANDLE)raw)!=FILE_TYPE_DISK) return -1;
    /* Reopen the held object for an independent cursor. Use the handle
       directly so parallel reads do not compete for CRT descriptors. */
    HANDLE reopened=ReOpenFile((HANDLE)raw, GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, 0);
    if (reopened==INVALID_HANDLE_VALUE) return -1;
    LARGE_INTEGER position;
    position.QuadPart=(LONGLONG)at;
    DWORD count=0;
    int got=-1;
    if (SetFilePointerEx(reopened, position, NULL, FILE_BEGIN)) {
        if (!capacity || ReadFile(reopened, data, capacity, &count, NULL)) got=(int)count;
        else if (GetLastError()==ERROR_HANDLE_EOF) got=0;
    }
    return CloseHandle(reopened) ? got : -1;
#else
    long count;
    do count=(long)pread(file,data,capacity,(off_t)at); while (count<0 && errno==EINTR);
    return count<0 ? -1 : (int)count;
#endif
}
#endif
#if defined(__linux__) && !defined(UNI_FILE_DESCRIPTORS_ONLY) && !defined(UNI_FREESTANDING)
#define UNI_TOKEN_FILE_WRITE 1
#undef uni_file_write_cancel
#define uni_file_write_cancel(fd,p,n,cancel) uni_file_output_token(fd,p,n,cancel)
#endif
/* Every byte or failure: short writes continue. */
static inline int uni_file_output_token(uni_i32 file, const uni_u8 *data, uni_u64 count, uni_i64 cancel) {
#ifdef UNI_TOKEN_FILE_WRITE
    /* A live token encodes an absolute monotonic deadline. Never restart
       its budget after EINTR or after accepting part of the input. */
    uni_i64 limit = cancel >= 5 && (cancel & 1) ? cancel / 2 - 2 : -1;
#else
    (void)cancel;
#endif
    while (count) {
#ifdef UNI_TOKEN_FILE_WRITE
        if (limit >= 0 && uni_monotonic_ns() >= limit) return -2;
#endif
        unsigned chunk=count>0x40000000u ? 0x40000000u : (unsigned)count;
        long wrote=(long)uni_sys_write(file,data,chunk);
        if (wrote<0 && errno==EINTR) continue;
        if (wrote<=0) return 1;
        data+=wrote; count-=(uni_u64)wrote;
    }
    return 0;
}
static int uni_file_output(uni_i32 file, const uni_u8 *data, uni_u64 count) {
    return uni_file_output_token(file,data,count,0);
}
/* The working directory has no descriptor. Reject its negative sentinel
   here because the Windows CRT invokes its invalid-parameter handler on it. */
static int uni_file_close(uni_i32 file) { return file<0 || uni_sys_close(file)!=0; }
static int uni_file_sync(uni_i32 file) {
#ifdef _WIN32
    if (file<0) return UNI_FILE_FAILED;
    struct _stat64 info;
    if (!_fstat64(file,&info) && (info.st_mode&_S_IFMT)==_S_IFDIR) return UNI_FILE_NO_SYNC;
#endif
    int failed;
    do failed=uni_sys_sync(file); while (failed && errno==EINTR);
    return failed!=0;
}
#ifdef UNI_FILE_TIME_RUNTIME_H
static int uni_file_modified(uni_i32 file, uni_u8 *out, uni_u64 capacity) {
    if (capacity<8) return UNI_FILE_FAILED;
    int64_t nanos;
    int status=uni_file_modified_ns(file,&nanos);
    if (!status) for (int i=0;i<8;i++) out[i]=(uni_u8)((uni_u64)nanos>>(8*i));
    return status;
}
#endif
/* The size in bytes of an open file, or -1. */
static uni_i64 uni_file_size(uni_i32 file) {
#ifdef _WIN32
    struct _stat64 info;
    return _fstat64(file,&info) ? -1 : (uni_i64)info.st_size;
#else
    struct stat info;
    return uni_file_stat(file,&info) ? -1 : (uni_i64)info.st_size;
#endif
}
/* Classify the held object, without consulting its path or moving its cursor. */
static int uni_file_kind(uni_i32 file) {
    if (file<0) return UNI_FILE_FAILED;
    int failed;
#ifdef _WIN32
    struct _stat64 info;
#ifdef _MSC_VER
    _invalid_parameter_handler previous=_set_thread_local_invalid_parameter_handler(uni_kind_invalid_parameter);
#endif
    do failed=_fstat64(file,&info); while (failed && errno==EINTR);
#ifdef _MSC_VER
    int cause=errno;
    _set_thread_local_invalid_parameter_handler(previous);
    errno=cause;
#endif
    if (!failed) {
        switch (info.st_mode&_S_IFMT) {
        case _S_IFREG: return 0;
        case _S_IFDIR: case _S_IFCHR: case _S_IFIFO: return 1;
        default: return UNI_FILE_UNAVAILABLE;
        }
    }
#else
    struct stat info;
    failed=uni_file_stat(file,&info);
    if (!failed) {
        if (S_ISREG(info.st_mode)) return 0;
        if (S_ISDIR(info.st_mode) || S_ISCHR(info.st_mode) || S_ISBLK(info.st_mode) ||
            S_ISFIFO(info.st_mode) || S_ISLNK(info.st_mode) || S_ISSOCK(info.st_mode)) return 1;
        return UNI_FILE_UNAVAILABLE;
    }
#endif
    if (uni_file_failure(errno)==UNI_FILE_DENIED) return UNI_FILE_DENIED;
    if (errno==ENOSYS) return UNI_FILE_UNAVAILABLE;
#ifdef ENOTSUP
    if (errno==ENOTSUP) return UNI_FILE_UNAVAILABLE;
#endif
#ifdef EOPNOTSUPP
    if (errno==EOPNOTSUPP) return UNI_FILE_UNAVAILABLE;
#endif
    return UNI_FILE_FAILED;
}
/* Cut or grow an open file to size bytes: 0, or -1 on failure. */
static int uni_file_truncate(uni_i32 file, uni_u64 size) {
    if (size>>63) return -1;
#ifdef _WIN32
    if (!_chsize_s(file,(long long)size)) return 0;
    /* A handle of dir.append may only add to the file, and SetEndOfFile wants
       GENERIC_WRITE. Open the same file again for this one call. The flush first
       refuses a handle that may neither write nor append. */
    if (_commit(file)) return -1;
    void *opened=ReOpenFile((void *)_get_osfhandle(file),0x40000000UL,7,0); /* GENERIC_WRITE, all sharing */
    if (opened==(void *)(intptr_t)-1) return -1;
    int writer=uni_win_file_descriptor(opened,_O_WRONLY);
    if (writer<0) return -1;
    int failed=_chsize_s(writer,(long long)size);
    _close(writer);
    return failed ? -1 : 0;
#else
    int failed;
    do failed=ftruncate(file,(off_t)size); while (failed && errno==EINTR);
    return failed ? -1 : 0;
#endif
}
#endif
#ifndef UNI_FILE_DESCRIPTORS_ONLY
#if defined(__linux__) && !defined(__wasm__) && !defined(UNI_FREESTANDING)
static int uni_file_optional_sync_status(int result) {
    if (!result) return 0;
    if (errno==ENOSYS || errno==EOPNOTSUPP || errno==EINVAL) return UNI_FILE_NO_SYNC;
    return UNI_FILE_FAILED;
}
#endif
/* WRITE alone starts writeout. Never request a wait or substitute a barrier. */
static int uni_file_writeback(uni_i32 file, uni_u64 offset, uni_u64 length) {
    if (file<0 || !length || offset>>63 || length>0x7fffffffffffffffULL-offset) return UNI_FILE_FAILED;
#if defined(__linux__) && !defined(__wasm__) && !defined(UNI_FREESTANDING) && defined(SYNC_FILE_RANGE_WRITE)
    int result;
    do result=sync_file_range(file,offset,length,SYNC_FILE_RANGE_WRITE); while (result && errno==EINTR);
    return uni_file_optional_sync_status(result);
#else
    return UNI_FILE_NO_SYNC;
#endif
}
static int uni_file_sync_data(uni_i32 file) {
    if (file<0) return UNI_FILE_FAILED;
#if defined(__linux__) && !defined(__wasm__) && !defined(UNI_FREESTANDING)
    int result;
    do result=fdatasync(file); while (result && errno==EINTR);
    return uni_file_optional_sync_status(result);
#else
    return UNI_FILE_NO_SYNC;
#endif
}
static int uni_file_read_some(uni_i32 file, uni_u8 *data, uni_u64 capacity) {
    int got=uni_file_input(file,data,capacity>0xffffffffULL ? 0xffffffffu : (uni_u32)capacity);
    if (got>0 && (uni_u64)got>capacity) uni_trap();
    return got;
}
#ifdef UNI_FILE_AT
static int uni_file_read_at(uni_i32 file, uni_u8 *data, uni_u64 capacity, uni_u64 at) {
    int got=uni_file_input_at(file,data,capacity>0x40000000ULL ? 0x40000000u : (uni_u32)capacity,at);
    if (got>0 && (uni_u64)got>capacity) uni_trap();
    return got;
}
#if defined(__linux__) && !defined(__wasm__) && !defined(UNI_FREESTANDING)
/* The ordinary hosted Linux path can recheck between pread attempts.
   A completed call owns its result, including EOF and hard errors. */
#define UNI_TOKEN_POSITIONED_READ 1
#undef uni_file_read_at_cancel
static inline int uni_file_read_at_cancel(uni_i32 file, uni_u8 *data, uni_u64 capacity,
                                          uni_u64 at, uni_i64 cancel) {
    if (cancel < 5 || !(cancel & 1)) return uni_file_read_at(file, data, capacity, at);
    if (at >> 63) return -1;
    off_t offset = (off_t)at;
    if ((uni_u64)offset != at) return -1;
    uni_i64 limit = cancel / 2 - 2;
    if (capacity > 0x40000000ULL) capacity = 0x40000000ULL;
#ifdef UNI_FILE_NOWAIT
    if (capacity) {
        struct timespec end = {(time_t)(limit / 1000000000), (long)(limit % 1000000000)};
        if (end.tv_sec == limit / 1000000000) {
            int got = uni_nowait_read(file, data, (uint32_t)capacity, offset, &end, 0);
            if (got != UNI_NOWAIT_FALLBACK) return got;
        }
    }
#endif
    for (;;) {
        if (uni_monotonic_ns() >= limit) return -2;
        long got = (long)pread(file, data, (size_t)capacity, offset);
        if (got < 0 && errno == EINTR) continue;
        if (got > 0 && (uni_u64)got > capacity) uni_trap();
        return got < 0 ? -1 : (int)got;
    }
}
#endif
#endif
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
#endif /* UNI_FILE_DESCRIPTORS_ONLY */
