/* core:process, emitted only for programs that run another one. posix_spawnp
   starts the child; Linux bounded runs drain both pipes into capped files.
   Wasm imports of core:process are E209 before any C is compiled. */
#include <signal.h>
#include <spawn.h>
#include <sys/wait.h>
extern char **environ;
#if defined(__linux__) || defined(__APPLE__)
/* Close-on-exec from the start: a child that another thread starts between two
   calls would inherit the file. Generated C may select POSIX feature macros
   that hide the declaration. */
extern int mkostemp(char *, int);
#define uni_process_temporary(name) mkostemp(name,O_CLOEXEC)
#else
static int uni_process_temporary(char *name) {
    int handle=mkstemp(name);
    if (handle>=0 && fcntl(handle,F_SETFD,FD_CLOEXEC)<0) {
        unlink(name); close(handle);
        return -1;
    }
    return handle;
}
#endif
static int uni_process_capture(void) {
    const char *folder=getenv("TMPDIR");
    char name[4096];
    if (!folder || !*folder) folder="/tmp";
    if (snprintf(name,sizeof name,"%s/crank-process-XXXXXX",folder)>=(int)sizeof name) return -1;
    int handle=uni_process_temporary(name);
    if (handle<0) return -1;
    /* Do not let a child write to a named file. */
    if (unlink(name)<0) {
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
typedef struct {
    int reader, writer, file;
    uni_u64 remaining;
} uni_process_stream;

static int uni_process_close_readers(uni_process_stream streams[2]) {
    int result=0;
    for (int i=0; i<2; ++i) {
        if (streams[i].reader>=0 && close(streams[i].reader)<0) result=-1;
        streams[i].reader=-1;
    }
    return result;
}

#ifdef __linux__
#include <poll.h>
#include <sys/ioctl.h>
/* Generated C may select POSIX feature macros without _GNU_SOURCE. */
extern int pipe2(int [2], int);
static int uni_process_pipe(uni_process_stream *stream) {
    int ends[2];
    if (pipe2(ends,O_CLOEXEC)<0) return -1;
    stream->reader=ends[0];
    stream->writer=uni_file_above(ends[1]);
    return stream->writer<0 || fcntl(stream->reader,F_SETFL,O_NONBLOCK)<0 ? -1 : 0;
}

/* A short write at RLIMIT_FSIZE can be followed by EFBIG and SIGXFSZ.
   Leave the process disposition alone. Block only on this thread, and
   consume only a new signal from a failed write before restoring the mask.
   The kernel enforces the current limit even if it changes mid-capture. */
static int uni_process_store(int fd, const char *data, ssize_t keep) {
    sigset_t blocked, previous, pending;
    sigemptyset(&blocked);
    sigaddset(&blocked,SIGXFSZ);
    if (pthread_sigmask(SIG_BLOCK,&blocked,&previous)) return -1;
    int result=sigpending(&pending);
    for (ssize_t at=0; !result && at<keep;) {
        ssize_t written=write(fd,data+at,keep-at);
        if (written<0 && errno==EINTR) continue;
        if (written<=0) {
            if (written<0 && errno==EFBIG && !sigismember(&pending,SIGXFSZ)) {
                struct timespec zero={0,0};
                while (sigtimedwait(&blocked,NULL,&zero)<0 && errno==EINTR) {}
            }
            result=-1;
            break;
        }
        at+=written;
    }
    return pthread_sigmask(SIG_SETMASK,&previous,NULL) ? -1 : result;
}

/* Always consume a chunk, even if the prefix and truncation byte are full. */
static int uni_process_chunk(uni_process_stream *stream, int available) {
    char data[16384];
    int fd=stream->reader;
    if (available>(int)sizeof data) available=sizeof data;
    ssize_t n=read(fd,data,available);
    if (n<0) return errno==EAGAIN || errno==EINTR ? 0 : -1;
    if (!n) {
        stream->reader=-1;
        return close(fd)<0 ? -1 : 0;
    }
    ssize_t keep=(uni_u64)n>stream->remaining ? (ssize_t)stream->remaining : n;
    if (keep && uni_process_store(stream->file,data,keep)<0) return -1;
    stream->remaining-=keep;
    return (int)n;
}
static int uni_process_turn(uni_process_stream streams[2], int delay) {
    struct pollfd fds[2]={{streams[0].reader,POLLIN,0},{streams[1].reader,POLLIN,0}};
    int ready=poll(fds,2,delay);
    if (ready<0) return errno==EINTR ? 0 : -1;
    for (int i=0; i<2; ++i)
        if (fds[i].revents && uni_process_chunk(&streams[i],16384)<0) return -1;
    return 0;
}
/* Do not wait for EOF from descendants. Snapshot both before reading either. */
static int uni_process_finish(uni_process_stream streams[2]) {
    int pending[2]={0,0};
    for (int i=0; i<2; ++i) {
        int fd=streams[i].reader;
        if (fd>=0 && ioctl(fd,FIONREAD,&pending[i])<0) return -1;
        if ((uni_u64)pending[i]>streams[i].remaining) pending[i]=(int)streams[i].remaining;
    }
    for (int i=0; i<2; ++i) {
        while (pending[i]>0) {
            int n=uni_process_chunk(&streams[i],pending[i]);
            if (n<=0) return -1;
            pending[i]-=n;
        }
    }
    return 0;
}
#endif
/* The spawning thread exclusively owns this child until waitpid reaps it.
   A finite wait polls only that PID, leaving the host's SIGCHLD handler alone.
   Recheck completion before acting on expiry, even for a zero budget. */
static int uni_process_wait(pid_t child, int *status, int timeout_ms, uni_process_stream *streams, int result, int group) {
    uni_u64 start=0, budget=(uni_u64)timeout_ms*1000000, step=1000000;
    if (!result && timeout_ms>=0) result=uni_process_now(&start);
    while (!result && (timeout_ms>=0 || streams)) {
        pid_t ready=waitpid(child,status,WNOHANG);
        if (ready==child) {
#ifdef __linux__
            if (streams) return uni_process_finish(streams);
#endif
            return 0;
        }
        if (ready<0) {
            if (errno==EINTR) continue;
            if (errno==ECHILD) return -1;
            result=-1;
            break;
        }
        uni_u64 delay=step;
        if (step<16000000) step*=2;
        if (timeout_ms>=0) {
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
            if (delay>budget-elapsed) delay=budget-elapsed;
        }
#ifdef __linux__
        if (streams) {
            result=uni_process_turn(streams,(int)((delay+999999)/1000000));
            if (streams[0].reader<0 && streams[1].reader<0) streams=NULL;
            continue;
        }
#endif
        struct timespec nap={0,(long)delay};
        if (nanosleep(&nap,NULL)<0 && errno!=EINTR) result=-1;
    }
    /* Still reap after a racing exit or a failed termination request. */
    if (result) {
        /* Only the unreaped session leader can pin this group ID. Never
           signal a group after waitpid has collected the leader. */
        if (group && child>1 && kill(-child,SIGKILL)<0 && errno!=ESRCH) result=-1;
        if (kill(child,SIGKILL)<0 && errno!=ESRCH) result=-1;
        /* If termination was refused, a full pipe must not keep the child
           blocked forever while we wait for it without draining. */
        if (streams && uni_process_close_readers(streams)<0) result=-1;
    }
    while (waitpid(child,status,0)<0) if (errno!=EINTR) return -1;
    return result;
}
/* words: the program and each argument, ended by a zero byte. handles gets the
   two handles of the captured output; the result is the exit status, 128 and the
   signal, or a negative status: -4 not found, -5 permission denied, -1 failed.
   Timed forms have a third word with the wait budget in ms (-6 on expiry
   and reap). Extended forms end in a little-endian 64-bit prefix limit. */
static uni_i32 uni_process_run(const uni_u8 *words, uni_u64 length, uni_u8 *handles, uni_u64 room) {
    if (room<8 || length==0 || length>(1u<<30) || words[length-1]!=0) return -1;
    int group=room==24, explicit_env=room==28;
    uni_u64 split=length;
    if (explicit_env) {
        split=0;
        for (int i=19; i>=12; --i) split=(split<<8)|handles[i];
        if (!split || split>length || words[split-1]) return -1;
        if (*words && !strchr((const char *)words,'/')) return -1;
    }
    if (group) {
#if defined(__linux__) && defined(POSIX_SPAWN_SETSID)
        struct sigaction action;
        if (handles[12]!=1 || handles[13] || handles[14] || handles[15] ||
            sigaction(SIGCHLD,NULL,&action)<0 || action.sa_handler!=SIG_DFL ||
            (action.sa_flags&SA_NOCLDWAIT)) return -1;
#else
        return -1;
#endif
    }
    if (words[0]==0) return -4;
    int timeout_ms=-1;
    if (room==12 || room==20 || explicit_env || group) {
        if (handles[11]&128) return -1;
        timeout_ms=handles[8]|(handles[9]<<8)|(handles[10]<<16)|(handles[11]<<24);
    }
    size_t count=0;
    for (uni_u64 i=0; i<length; i++) count+=words[i]==0;
    char **argv=malloc((count+2)*sizeof *argv);
    if (!argv) return -1;
    size_t k=0, at=0;
    while (at<split) { argv[k++]=(char *)words+at; at+=strlen((char *)words+at)+1; }
    argv[k++]=NULL;
    char **envp=argv+k;
    while (at<length) { argv[k++]=(char *)words+at; at+=strlen((char *)words+at)+1; }
    argv[k]=NULL;
    int out=uni_process_capture(), err=out<0 ? -1 : uni_process_capture(), cause=-1;
    uni_process_stream pair[2]={{-1,-1,out,0},{-1,-1,err,0}}, *streams=NULL;
    int prepared=out>=0 && err>=0;
#ifdef __linux__
    if (prepared && (room==16 || room==20 || explicit_env || group)) {
        uni_u64 limit=0;
        for (int i=1; i<=8; ++i) limit=(limit<<8)|handles[room-i];
        if (limit!=(uni_u64)-1) {
            streams=pair;
            pair[0].remaining=pair[1].remaining=limit+1;
            prepared=!uni_process_pipe(pair) && !uni_process_pipe(pair+1);
        }
    }
#endif
    posix_spawn_file_actions_t actions;
    pid_t child;
    if (prepared && !posix_spawn_file_actions_init(&actions)) {
        cause=posix_spawn_file_actions_adddup2(&actions,streams ? pair[0].writer : out,1);
        if (!cause) cause=posix_spawn_file_actions_adddup2(&actions,streams ? pair[1].writer : err,2);
#if defined(__linux__) && defined(POSIX_SPAWN_SETSID)
        if (!cause && group) {
            posix_spawnattr_t attrs;
            cause=posix_spawnattr_init(&attrs);
            if (!cause) {
                cause=posix_spawnattr_setflags(&attrs,POSIX_SPAWN_SETSID);
                if (!cause) cause=posix_spawnp(&child,argv[0],&actions,&attrs,argv,environ);
                posix_spawnattr_destroy(&attrs);
            }
        } else
#endif
        if (!cause) {
            cause=explicit_env ? posix_spawn(&child,argv[0],&actions,0,argv,envp)
                               : posix_spawnp(&child,argv[0],&actions,0,argv,environ);
        }
        posix_spawn_file_actions_destroy(&actions);
    }
    free(argv);
    int status=0, failed=0;
    for (int i=0; i<2; ++i)
        if (pair[i].writer>=0 && close(pair[i].writer)<0) failed=-1;
    if (!cause) cause=uni_process_wait(child,&status,timeout_ms,streams,failed,group);
    if (uni_process_close_readers(pair)<0) cause=-1;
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
