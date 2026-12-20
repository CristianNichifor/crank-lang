/* Guard for an opt-in file-read pair. Both descriptors must remain
   exclusively held until the batch finishes. This tests the opened objects,
   without reading a path, moving a file position, or taking ownership. The
   caller still has to prove the task, buffer and ordering rules. */
#if !defined(_WIN32) && !defined(__wasm__) && (defined(__linux__) || defined(__APPLE__))
#define UNI_TASK_FILE_IDENTITY_SUPPORTED 1
#include <errno.h>
#include <sys/stat.h>
static inline int uni_task_files_independent(int left, int right) {
    if (left<0 || right<0 || left==right) return 0;
    int saved=errno;
    struct stat a, b;
    int independent=!fstat(left,&a) && S_ISREG(a.st_mode) && a.st_ino
#ifdef UNI_TASK_FILE_CANCEL_ENABLED
        /* A stop during the first lookup rules out another host call. */
        && !uni_task_file_guard_stopped()
#endif
        && !fstat(right,&b) && S_ISREG(b.st_mode) && b.st_ino
        && (a.st_dev!=b.st_dev || a.st_ino!=b.st_ino);
    errno=saved;
    return independent;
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
