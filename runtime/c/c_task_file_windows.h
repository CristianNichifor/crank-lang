/* Guarded synchronous file I/O. The host supplies stable local files,
   opened in binary mode, and keeps their descriptors live through the wait.
   Query only the held handles. No reopen, path lookup or cursor movement. */
#define UNI_TASK_FILE_IDENTITY_SUPPORTED 1
#ifndef UNI_TASK_FILE_LIMIT
#define UNI_TASK_FILE_LIMIT 2
#endif

#ifdef _MSC_VER
/* Network-only groups include the identity guard without the file runtime.
   Keep invalid descriptor handling local to this thread and lookup. */
static void uni_task_invalid_parameter(const wchar_t *expression, const wchar_t *function,
                                       const wchar_t *file, unsigned line, uintptr_t reserved) {
    (void)expression; (void)function; (void)file; (void)line; (void)reserved;
}
#endif

static inline int uni_task_win_disk_id(int file, FILE_ID_INFO *identity) {
#ifdef _MSC_VER
    _invalid_parameter_handler previous = _set_thread_local_invalid_parameter_handler(uni_task_invalid_parameter);
#endif
    intptr_t raw = _get_osfhandle(file);
#ifdef _MSC_VER
    _set_thread_local_invalid_parameter_handler(previous);
#endif
    if (!raw || raw == -1 || raw == -2) return 0;
    HANDLE handle = (HANDLE)raw;
    FILE_STANDARD_INFO info;
    FILE_BASIC_INFO basic;
    if (GetFileType(handle) != FILE_TYPE_DISK ||
        !GetFileInformationByHandleEx(handle, FileStandardInfo, &info, sizeof info) ||
        info.Directory || info.DeletePending ||
        !GetFileInformationByHandleEx(handle, FileBasicInfo, &basic, sizeof basic) ||
        (basic.FileAttributes & (FILE_ATTRIBUTE_DEVICE | FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY)) ||
        !GetFileInformationByHandleEx(handle, FileIdInfo, identity, sizeof *identity) ||
        !identity->VolumeSerialNumber) return 0;
    /* Do not truncate a ReFS ID to the older 64-bit file index. */
    for (unsigned i = 0; i < sizeof identity->FileId.Identifier; ++i)
        if (identity->FileId.Identifier[i]) return 1;
    return 0;
}

static inline int uni_task_files_distinct(const int *files, unsigned count) {
    if (!count || count > UNI_TASK_FILE_LIMIT) return 0;
    for (unsigned i = 0; i < count; ++i) {
        if (files[i] < 0) return 0;
        for (unsigned j = 0; j < i; ++j)
            if (files[i] == files[j]) return 0;
    }
    DWORD last = GetLastError();
    int saved = errno;
    FILE_ID_INFO ids[UNI_TASK_FILE_LIMIT];
    int distinct = 1;
    for (unsigned i = 0; i < count && distinct; ++i) {
#ifdef UNI_TASK_FILE_CANCEL_ENABLED
        if (i && uni_task_file_guard_stopped()) { distinct = 0; break; }
#endif
        if (!uni_task_win_disk_id(files[i], &ids[i])) { distinct = 0; break; }
        for (unsigned j = 0; j < i; ++j)
            if (ids[i].VolumeSerialNumber == ids[j].VolumeSerialNumber &&
                !memcmp(ids[i].FileId.Identifier, ids[j].FileId.Identifier, sizeof ids[i].FileId.Identifier)) {
                distinct = 0;
                break;
            }
    }
    errno = saved;
    SetLastError(last);
    return distinct;
}

static inline int uni_task_files_independent(int left, int right) {
    const int pair[2] = {left, right};
    return uni_task_files_distinct(pair, 2);
}
