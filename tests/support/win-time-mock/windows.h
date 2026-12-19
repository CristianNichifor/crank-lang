/* Only the Win32 calls and fields the timestamp adapter consumes. */
typedef void *HANDLE;
typedef uint32_t DWORD;
typedef struct {
    DWORD dwFileAttributes;
    struct { DWORD dwLowDateTime, dwHighDateTime; } ftLastWriteTime;
} BY_HANDLE_FILE_INFORMATION;
enum {
    ERROR_SUCCESS = 0, ERROR_ACCESS_DENIED, ERROR_PRIVILEGE_NOT_HELD,
    ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED, ERROR_CALL_NOT_IMPLEMENTED, ERROR_ARITHMETIC_OVERFLOW,
    FILE_TYPE_UNKNOWN = 0, FILE_TYPE_DISK = 1, FILE_TYPE_CHAR = 2,
    FILE_ATTRIBUTE_DIRECTORY = 16, FILE_ATTRIBUTE_DEVICE = 64
};

static DWORD error_code;
static void SetLastError(DWORD error) { error_code = error; }
static DWORD GetLastError(void) { return error_code; }

static DWORD GetFileType(HANDLE handle) {
    assert(error_code == ERROR_SUCCESS);
    switch ((uintptr_t)handle) {
        case 103: return FILE_TYPE_CHAR;
        case 108: return FILE_TYPE_UNKNOWN;
        case 109: SetLastError(ERROR_PRIVILEGE_NOT_HELD); return FILE_TYPE_UNKNOWN;
        default: return FILE_TYPE_DISK;
    }
}

static int GetFileInformationByHandle(HANDLE handle, BY_HANDLE_FILE_INFORMATION *info) {
    uint64_t ticks = UINT64_C(116444736000000000);
    info->dwFileAttributes = 0;
    switch ((uintptr_t)handle) {
        case 104: SetLastError(ERROR_ACCESS_DENIED); return 0;
        case 105: info->dwFileAttributes = FILE_ATTRIBUTE_DIRECTORY; break;
        case 110: info->dwFileAttributes = FILE_ATTRIBUTE_DEVICE; break;
        case 111: SetLastError(ERROR_NOT_SUPPORTED); return 0;
        case 112: SetLastError(999); return 0;
        case 113: ticks = UINT64_MAX; break;
        case 114: --ticks; break;
        case 115: ++ticks; break;
        case 116: SetLastError(ERROR_ARITHMETIC_OVERFLOW); return 0;
        default: abort();
    }
    info->ftLastWriteTime.dwHighDateTime = (DWORD)(ticks >> 32);
    info->ftLastWriteTime.dwLowDateTime = (DWORD)ticks;
    return 1;
}
