/* core:process, emitted only for programs that run another one. posix_spawnp
   starts the child; its stdout and stderr go to unlinked temporary files, read
   back after it ends, so no full pipe can stall it. Native only: a Wasm build of
   a program that imports core:process is E209 before any C is compiled. */
#include <signal.h>
#include <spawn.h>
#include <sys/wait.h>
extern char **environ;
static int uni_process_capture(void) {
    const char *folder=getenv("TMPDIR");
    char name[4096];
    if (!folder || !*folder) folder="/tmp";
    if (snprintf(name,sizeof name,"%s/crank-process-XXXXXX",folder)>=(int)sizeof name) return -1;
    int handle=mkstemp(name);
    if (handle<0) return -1;
    /* Do not let a child write to a named file or inherit a capture handle. */
    if (unlink(name)<0 || fcntl(handle,F_SETFD,FD_CLOEXEC)<0) {
        close(handle);
        return -1;
    }
    /* Keep both dup2 sources outside the child destinations. If stdin and
       stdout were closed, dup2(0,1) would overwrite the stderr source. */
    return uni_file_above(handle);
}
static void uni_process_word(uni_u8 *into, int value) {
    for (int i=0; i<4; i++) into[i]=(uni_u8)((unsigned)value>>(8*i));
}
static int uni_process_now(uni_u64 *now) {
#ifdef CLOCK_MONOTONIC
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC,&ts)<0) return -1;
    *now=(uni_u64)ts.tv_sec*1000000000+(uni_u64)ts.tv_nsec;
    return 0;
#else
    (void)now;
    return -1;
#endif
}
/* The spawning thread exclusively owns this child until waitpid reaps it.
   A finite wait polls only that PID, leaving the host's SIGCHLD handler alone.
   Recheck completion before acting on expiry, even for a zero budget. */
static int uni_process_wait(pid_t child, int *status, int timeout_ms) {
    int result=0;
    if (timeout_ms>=0) {
        uni_u64 start, budget=(uni_u64)timeout_ms*1000000, step=1000000;
        result=uni_process_now(&start);
        while (!result) {
            pid_t ready=waitpid(child,status,WNOHANG);
            if (ready==child) return 0;
            if (ready<0 && errno!=EINTR) {
                /* No longer our PID if an embedder has reaped it. */
                if (errno==ECHILD) return -1;
                result=-1;
                break;
            }
            uni_u64 now;
            if (uni_process_now(&now)<0 || now<start) {
                result=-1;
                break;
            }
            uni_u64 elapsed=now-start;
            if (elapsed>=budget) {
                result=-6;
                break;
            }
            uni_u64 delay=budget-elapsed;
            if (delay>step) delay=step;
            if (step<16000000) step*=2;
            struct timespec nap={0,(long)delay};
            if (nanosleep(&nap,NULL)<0 && errno!=EINTR) {
                result=-1;
                break;
            }
        }
        /* Still reap after a racing exit or a failed termination request. */
        if (kill(child,SIGKILL)<0 && errno!=ESRCH) result=-1;
    }
    while (waitpid(child,status,0)<0) if (errno!=EINTR) return -1;
    return result;
}
/* words: the program and each argument, ended by a zero byte. handles gets the
   two handles of the captured output; the result is the exit status, 128 and the
   signal, or a negative status: -4 not found, -5 permission denied, -1 failed.
   A third word supplies the wait budget in ms; -6 means timed out and reaped. */
static uni_i32 uni_process_run(const uni_u8 *words, uni_u64 length, uni_u8 *handles, uni_u64 room) {
    if (room<8 || length==0 || length>(1u<<30) || words[length-1]!=0) return -1;
    if (words[0]==0) return -4;
    int timeout_ms=-1;
    if (room==12) {
        if (handles[11]&128) return -1;
        timeout_ms=handles[8]|(handles[9]<<8)|(handles[10]<<16)|(handles[11]<<24);
    }
    size_t count=0;
    for (uni_u64 i=0; i<length; i++) count+=words[i]==0;
    char **argv=malloc((count+1)*sizeof *argv);
    if (!argv) return -1;
    for (size_t k=0, at=0; k<count; k++) { argv[k]=(char *)words+at; at+=strlen(argv[k])+1; }
    argv[count]=0;
    int out=uni_process_capture(), err=out<0 ? -1 : uni_process_capture(), cause=-1;
    posix_spawn_file_actions_t actions;
    pid_t child;
    if (out>=0 && err>=0 && !posix_spawn_file_actions_init(&actions)) {
        cause=posix_spawn_file_actions_adddup2(&actions,out,1);
        if (!cause) cause=posix_spawn_file_actions_adddup2(&actions,err,2);
        if (!cause) cause=posix_spawnp(&child,argv[0],&actions,0,argv,environ);
        posix_spawn_file_actions_destroy(&actions);
    }
    free(argv);
    int status=0;
    if (!cause) cause=uni_process_wait(child,&status,timeout_ms);
    if (cause || lseek(out,0,SEEK_SET)<0 || lseek(err,0,SEEK_SET)<0) {
        int out_failed=out>=0 && close(out)<0;
        int err_failed=err>=0 && close(err)<0;
        if (cause==-6) return out_failed || err_failed ? -1 : -6;
        return cause==ENOENT || cause==ENOTDIR ? -4 : cause==EACCES || cause==EPERM ? -5 : -1;
    }
    uni_process_word(handles,out);
    uni_process_word(handles+4,err);
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128+WTERMSIG(status);
}
