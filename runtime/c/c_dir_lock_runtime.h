/* core.file_lock.try_lock. The persistent name identifies a regular file.
   Only transfer an open description after the kernel grants the lock. */
#define UNI_DIR_LOCK_BUSY (-14)
#define UNI_DIR_LOCK_UNSUPPORTED (-15)
static int uni_dir_lock(uni_i32 dir, const uni_u8 *path, uni_u64 length) {
#if !defined(__wasm__) && !defined(_WIN32) && (defined(__linux__) || defined(__APPLE__))
    if (dir < -1 || length>0xffffffffULL) return UNI_FILE_INVALID_PATH;
    char name[UNI_DIR_NAME];
    int folder, status=uni_dir_walk(dir,path,(uni_u32)length,&folder,name);
    if (status) return status;
    /* uni_dir_at sets O_CLOEXEC atomically, including when moving fd 0..2. */
    int file=uni_dir_at(folder,name,O_WRONLY|O_CREAT|O_NOFOLLOW|O_NONBLOCK|O_NOCTTY);
    if (file<0) status=uni_dir_failure(folder,name,errno);
    uni_dir_leave(dir,folder);
    if (status) return status;
    struct stat info;
    if (uni_file_stat(file,&info)) status=uni_lock_failure(errno);
    else if (!S_ISREG(info.st_mode)) status=UNI_FILE_NOT_REGULAR;
    else status=uni_regular_try_lock(file);
    if (status==UNI_LOCK_ACQUIRED) return file;
    close(file);
    if (status==UNI_LOCK_BUSY) return UNI_DIR_LOCK_BUSY;
    if (status==UNI_LOCK_UNAVAILABLE) return UNI_DIR_LOCK_UNSUPPORTED;
    return status;
#else
    (void)dir; (void)path; (void)length;
    return UNI_DIR_LOCK_UNSUPPORTED;
#endif
}
