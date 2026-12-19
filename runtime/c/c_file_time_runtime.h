/* Private timestamp adapter prototype. It is not included by generated C.
   Status and value are separate: every signed i64 timestamp, including -1,
   can be a valid time in nanoseconds since the Unix epoch. */
#ifndef UNI_FILE_TIME_RUNTIME_H
#define UNI_FILE_TIME_RUNTIME_H
#include <stdint.h>

#define UNI_FILE_TIME_FAILED (-1)
#define UNI_FILE_TIME_UNAVAILABLE (-2)
#define UNI_FILE_TIME_DENIED (-5)
#define UNI_FILE_TIME_NS INT64_C(1000000000)

/* POSIX gives floor seconds and a nonnegative fractional part. Check the
   endpoints before multiplying, including the partially representable second
   at the lower end of the range. Leave the output alone on failure. */
static inline int uni_file_time_from_parts(int64_t seconds, int64_t nanos, int64_t *out) {
    if (nanos<0 || nanos>=UNI_FILE_TIME_NS) return UNI_FILE_TIME_FAILED;
    int64_t min_seconds=INT64_MIN/UNI_FILE_TIME_NS-1;
    int64_t min_nanos=INT64_MIN%UNI_FILE_TIME_NS+UNI_FILE_TIME_NS;
    if (seconds<min_seconds || seconds>INT64_MAX/UNI_FILE_TIME_NS) return UNI_FILE_TIME_UNAVAILABLE;
    if (seconds==min_seconds) {
        if (nanos<min_nanos) return UNI_FILE_TIME_UNAVAILABLE;
        *out=INT64_MIN+(nanos-min_nanos);
    } else {
        if (seconds==INT64_MAX/UNI_FILE_TIME_NS && nanos>INT64_MAX%UNI_FILE_TIME_NS)
            return UNI_FILE_TIME_UNAVAILABLE;
        *out=seconds*UNI_FILE_TIME_NS+nanos;
    }
    return 0;
}

/* Windows FILETIME uses unsigned 100 ns ticks since 1601. Subtract in the
   unsigned domain before scaling, including dates before the Unix epoch. */
static inline int uni_file_time_from_ticks(uint64_t ticks, int64_t *out) {
    const uint64_t epoch=UINT64_C(116444736000000000);
    uint64_t distance=ticks<epoch ? epoch-ticks : ticks-epoch;
    /* Neither signed endpoint is divisible by 100. */
    if (distance>INT64_MAX/100) return UNI_FILE_TIME_UNAVAILABLE;
    int64_t nanos=(int64_t)distance*100;
    *out=ticks<epoch ? -nanos : nanos;
    return 0;
}

/* WASI preview 1 file times are unsigned nanoseconds. A value above the
   signed range may also be a negative time wrapped by the provider. */
static inline int uni_file_time_from_wasi(int cause, uint8_t kind, uint64_t nanos, int64_t *out) {
    if (cause==2 || cause==63 || cause==69 || cause==76) return UNI_FILE_TIME_DENIED;
    if (cause==52 || cause==58 || cause==61) return UNI_FILE_TIME_UNAVAILABLE; /* nosys, notsup, overflow */
    if (cause) return UNI_FILE_TIME_FAILED;
    if (kind!=4 || nanos>INT64_MAX) return UNI_FILE_TIME_UNAVAILABLE;
    *out=(int64_t)nanos;
    return 0;
}

#if defined(_WIN32) && defined(_MSC_VER) && !defined(__wasm__)
#include <windows.h>
#include <io.h>
#include <stdlib.h>

/* A closed CRT descriptor normally invokes the invalid-parameter handler.
   Match the file-kind adapter and suppress it on this thread only. */
static void uni_time_invalid_parameter(const wchar_t *expression, const wchar_t *function,
                                       const wchar_t *file, unsigned line, uintptr_t reserved) {
    (void)expression; (void)function; (void)file; (void)line; (void)reserved;
}

static inline int uni_file_time_windows_error(DWORD cause) {
    if (cause==ERROR_ACCESS_DENIED || cause==ERROR_PRIVILEGE_NOT_HELD) return UNI_FILE_TIME_DENIED;
    if (cause==ERROR_INVALID_FUNCTION || cause==ERROR_NOT_SUPPORTED || cause==ERROR_CALL_NOT_IMPLEMENTED
        || cause==ERROR_ARITHMETIC_OVERFLOW)
        return UNI_FILE_TIME_UNAVAILABLE;
    return UNI_FILE_TIME_FAILED;
}

static inline int uni_file_modified_ns(int file, int64_t *out) {
    if (file<0) return UNI_FILE_TIME_FAILED;
    _invalid_parameter_handler previous=_set_thread_local_invalid_parameter_handler(uni_time_invalid_parameter);
    intptr_t raw=_get_osfhandle(file);
    _set_thread_local_invalid_parameter_handler(previous);
    if (raw==-1 || raw==-2) return UNI_FILE_TIME_FAILED;
    HANDLE handle=(HANDLE)raw;
    SetLastError(ERROR_SUCCESS);
    DWORD type=GetFileType(handle);
    if (type==FILE_TYPE_UNKNOWN) {
        DWORD cause=GetLastError();
        if (cause!=ERROR_SUCCESS) return uni_file_time_windows_error(cause);
    }
    if (type!=FILE_TYPE_DISK) return UNI_FILE_TIME_UNAVAILABLE;
    /* Query classification and the last-write FILETIME on the same held
       handle, without needing a path or a cursor-changing operation. */
    BY_HANDLE_FILE_INFORMATION info;
    if (!GetFileInformationByHandle(handle,&info)) return uni_file_time_windows_error(GetLastError());
    if (info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_DEVICE))
        return UNI_FILE_TIME_UNAVAILABLE;
    uint64_t ticks=((uint64_t)info.ftLastWriteTime.dwHighDateTime<<32) | info.ftLastWriteTime.dwLowDateTime;
    return uni_file_time_from_ticks(ticks,out);
}
#elif !defined(__wasm__) && !defined(_WIN32)
#include <errno.h>
#include <sys/stat.h>
#include <unistd.h>

static inline int uni_file_modified_ns(int file, int64_t *out) {
    if (file<0) return UNI_FILE_TIME_FAILED;
    struct stat info;
    int failed;
    do failed=fstat(file,&info); while (failed && errno==EINTR);
    if (failed) {
        if (errno==EACCES || errno==EPERM || errno==EROFS) return UNI_FILE_TIME_DENIED;
        if (errno==ENOSYS || errno==ENOTSUP || errno==EOPNOTSUPP || errno==EOVERFLOW)
            return UNI_FILE_TIME_UNAVAILABLE;
        return UNI_FILE_TIME_FAILED;
    }
    if (!S_ISREG(info.st_mode)) return UNI_FILE_TIME_UNAVAILABLE;
#ifdef __APPLE__
    return uni_file_time_from_parts(info.st_mtimespec.tv_sec,info.st_mtimespec.tv_nsec,out);
#else
    return uni_file_time_from_parts(info.st_mtim.tv_sec,info.st_mtim.tv_nsec,out);
#endif
}
#endif
#endif
