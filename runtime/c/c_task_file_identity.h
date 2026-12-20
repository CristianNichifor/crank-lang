/* Check the opened objects without reading a path, moving a file position
   or taking ownership. The caller holds all loans through the group wait. */
#if !defined(_WIN32) && !defined(__wasm__) && (defined(__linux__) || defined(__APPLE__))
#define UNI_TASK_FILE_IDENTITY_SUPPORTED 1
#ifndef UNI_TASK_FILE_LIMIT
#define UNI_TASK_FILE_LIMIT 2
#endif
#include <errno.h>
#include <sys/types.h>
#include <sys/stat.h>
static inline int uni_task_files_distinct(const int *files, unsigned count) {
    if (count<2 || count>UNI_TASK_FILE_LIMIT) return 0;
    for (unsigned i=0; i<count; ++i) {
        if (files[i]<0) return 0;
        for (unsigned j=0; j<i; ++j)
            if (files[i]==files[j]) return 0;
    }
    int saved=errno;
    struct { dev_t device; ino_t inode; } identity[UNI_TASK_FILE_LIMIT];
    int independent=1;
    for (unsigned i=0; i<count && independent; ++i) {
#ifdef UNI_TASK_FILE_CANCEL_ENABLED
        /* A stop during a lookup rules out another host call. */
        if (i && uni_task_file_guard_stopped()) { independent=0; break; }
#endif
        struct stat info;
        if (fstat(files[i],&info) || !S_ISREG(info.st_mode) || !info.st_ino) {
            independent=0;
            break;
        }
        identity[i].device=info.st_dev;
        identity[i].inode=info.st_ino;
        for (unsigned j=0; j<i; ++j)
            if (info.st_dev==identity[j].device && info.st_ino==identity[j].inode) {
                independent=0;
                break;
            }
    }
    errno=saved;
    return independent;
}
static inline int uni_task_files_independent(int left, int right) {
    const int pair[2]={left,right};
    return uni_task_files_distinct(pair,2);
}
#else
#define UNI_TASK_FILE_IDENTITY_SUPPORTED 0
static inline int uni_task_files_independent(int left, int right) {
    (void)left; (void)right;
    return 0;
}
#endif

/* Only a compiler-validated pair of read calls may use this seam. Their
   frames are live and their simple arguments have been captured; the caller
   keeps both loans until the group returns. A failed guard selects the
   existing source-order caller path, even if a pool is already running. A
   successful guard still uses the normal bounded pool and caller-runs rules.
   Both results are ready before the caller performs either implicit join. */
#if defined(UNI_THREADS) && UNI_THREADS
static inline void uni_task_file_pair(uni_task *first, int left, uni_task *second, int right, uni_u8 executor) {
    uni_task *pair[2]={first,second};
#if UNI_TASK_FILE_IDENTITY_SUPPORTED && UNI_THREADS >= 2 && !defined(UNI_MEMORY_LIMIT)
#ifdef UNI_TASK_FILE_CANCEL_ENABLED
    /* Observe a stop during either identity query even if the descriptors
       turn out to alias. Both caller-side thunks must see the same stop. */
    const uni_u8 checked_identity=executor;
#endif
    if (executor && !uni_task_files_independent(left,right)) executor=0;
#ifdef UNI_TASK_FILE_CANCEL_ENABLED
    if (checked_identity && uni_task_file_guard_stopped()) executor=0;
#endif
#else
    (void)left; (void)right;
    executor=0;
#endif
    uni_task_group(pair,2,executor);
}
#endif
