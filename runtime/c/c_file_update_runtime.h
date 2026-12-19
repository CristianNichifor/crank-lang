/* Private probe only. Include after c_files_runtime.h and c_dir_runtime.h
   on POSIX. Borrow a live directory with read and write authority. Return
   an owned handle only on success, never a descriptor in the status word. */
#include "c_file_locks_runtime.h"

static inline int uni_open_locked_existing(int dir, unsigned rights, const unsigned char *path,
                                           unsigned long long length, int append, int *out) {
    if (rights!=3) return UNI_LOCK_DENIED;
    if (dir<0) return UNI_LOCK_FAILED; /* No implicit working directory. */
#if !defined(__wasm__) && !defined(_WIN32) && (defined(__linux__) || defined(__APPLE__))
    if (length>0xffffffffULL) return UNI_FILE_INVALID_PATH;
    char name[UNI_DIR_NAME];
    int folder, status=uni_dir_walk(dir,path,(unsigned)length,&folder,name);
    if (status) return status;
    int access=append ? O_WRONLY|O_APPEND : O_RDWR;
    int file=uni_dir_at(folder,name,access|O_NONBLOCK|O_NOFOLLOW|O_NOCTTY);
    if (file<0) status=uni_dir_failure(folder,name,errno);
    uni_dir_leave(dir,folder);
    if (status) return status;
    status=uni_file_try_lock(file);
    if (status) close(file);
    else *out=file;
    return status;
#else
    (void)path; (void)length; (void)append; (void)out;
    return UNI_LOCK_UNAVAILABLE;
#endif
}

static inline int uni_open_locked_update(int dir, unsigned rights, const unsigned char *path,
                                         unsigned long long length, int *out) {
    return uni_open_locked_existing(dir,rights,path,length,0,out);
}

static inline int uni_open_locked_append(int dir, unsigned rights, const unsigned char *path,
                                         unsigned long long length, int *out) {
    return uni_open_locked_existing(dir,rights,path,length,1,out);
}

/* Never pass O_TRUNC to open. Only empty the description we already locked. */
static inline int uni_open_locked_empty(int dir, unsigned rights, const unsigned char *path,
                                        unsigned long long length, int *out) {
    int file;
    int status=uni_open_locked_update(dir,rights,path,length,&file);
    if (status) return status;
#if !defined(__wasm__) && !defined(_WIN32) && (defined(__linux__) || defined(__APPLE__))
    if (uni_file_truncate(file,0)) {
        status=uni_lock_failure(errno);
        uni_file_close(file);
        return status;
    }
    *out=file;
    return UNI_LOCK_ACQUIRED;
#else
    (void)out;
    return UNI_LOCK_UNAVAILABLE;
#endif
}
