/* process.Children, included after the process runtime of the host. The program
   owns the state of each running child in a slot of 72 bytes: 56 for a
   uni_child, a tag that is not looked at here, and the limit of each stream.
   An ended child leaves the handles of its two captures and its status in the
   slot, as little-endian words at 0, 4 and 40. Only the process id or handle in
   a slot is waited for or killed, and it is cleared when the child is reaped.
   Everything here is made close-on-exec in the call that makes it, because
   another thread, or the next start, may launch a child at any moment. */
#define UNI_CHILD_SLOT 72
#ifndef _WIN32
extern int mkostemp(char *, int);
typedef struct {
    uni_process_stream stream[2];
    pid_t process;
} uni_child;

static int uni_child_capture(void) {
    const char *folder=getenv("TMPDIR");
    char name[4096];
    if (!folder || !*folder) folder="/tmp";
    if (snprintf(name,sizeof name,"%s/crank-process-XXXXXX",folder)>=(int)sizeof name) return -1;
    int handle=mkostemp(name,O_CLOEXEC);
    if (handle<0) return -1;
    if (unlink(name)<0) { close(handle); return -1; }
    return uni_file_above(handle);
}

static void uni_child_close(int *handle) {
    if (*handle>=0) close(*handle);
    *handle=-1;
}

/* -1 when an embedder that ignores SIGCHLD has had it reaped. */
static int uni_child_reap(uni_child *child, int *status) {
    pid_t process=child->process, done;
    child->process=0;
    while ((done=waitpid(process,status,0))<0 && errno==EINTR) {}
    return done==process ? 0 : -1;
}

/* 0 while it runs, 1 when it was reaped, -1 when somebody else reaped it. */
static int uni_child_ended(uni_child *child, int *status) {
    pid_t done=waitpid(child->process,status,WNOHANG);
    if (!done || (done<0 && errno==EINTR)) return 0;
    child->process=0;
    return done<0 ? -1 : 1;
}

static uni_i32 uni_child_launch(uni_child *child, char **argv, uni_u64 limit) {
    int writer[2]={-1,-1}, cause=-1;
    posix_spawn_file_actions_t actions;
    for (int i=0; i<2; ++i) {
        uni_process_stream *stream=&child->stream[i];
        writer[i]=stream->file=uni_child_capture();
        if (stream->file<0) goto done;
#ifdef __linux__
        if (limit!=(uni_u64)-1) {
            stream->remaining=limit+1;
            int failed=uni_process_pipe(stream);
            writer[i]=stream->writer;
            if (failed) goto done;
        }
#endif
    }
    if (posix_spawn_file_actions_init(&actions)) goto done;
    cause=posix_spawn_file_actions_addopen(&actions,0,"/dev/null",O_RDONLY,0);
    for (int i=0; i<2 && !cause; ++i) cause=posix_spawn_file_actions_adddup2(&actions,writer[i],i+1);
    if (!cause) cause=posix_spawnp(&child->process,argv[0],&actions,NULL,argv,environ);
    posix_spawn_file_actions_destroy(&actions);
done:
    for (int i=0; i<2; ++i) {
        uni_child_close(&child->stream[i].writer);
        if (!cause) continue;
        uni_child_close(&child->stream[i].reader);
        uni_child_close(&child->stream[i].file);
    }
    (void)limit;
    return !cause ? 0 : cause==ENOENT || cause==ENOTDIR ? -4 : cause==EACCES || cause==EPERM ? -5 : -1;
}

static uni_i32 uni_child_begin(uni_child *child, const uni_u8 *words, uni_u64 length, uni_u64 limit) {
    size_t count=0;
    if (length>(1u<<30)) return -1;
    for (uni_u64 i=0; i<length; ++i) count+=words[i]==0;
    char **argv=malloc((count+1)*sizeof *argv);
    if (!argv) return -1;
    for (size_t i=0, at=0; i<count; ++i) {
        argv[i]=(char *)words+at;
        at+=strlen(argv[i])+1;
    }
    argv[count]=NULL;
    for (int i=0; i<2; ++i) child->stream[i]=(uni_process_stream){-1,-1,-1,0};
    int result=uni_child_launch(child,argv,limit);
    free(argv);
    return result;
}

/* Take the captures of a reaped child back to their start. */
static int uni_child_collect(uni_child *child) {
    int result=0;
#ifdef __linux__
    if (uni_process_finish(child->stream)<0) result=-1;
#endif
    for (int i=0; i<2; ++i) {
        uni_child_close(&child->stream[i].reader);
        if (lseek(child->stream[i].file,0,SEEK_SET)<0) result=-1;
    }
    return result;
}

/* 1 when the child ended, with its status, 0 while it runs. A capture that
   fails ends its own child only. */
static int uni_child_ask(uni_child *child, uni_i32 *result, int *moved) {
    int status=0, ended=uni_child_ended(child,&status);
#ifdef __linux__
    for (int i=0; i<2 && !ended; ++i) {
        if (child->stream[i].reader<0) continue;
        int count=uni_process_chunk(&child->stream[i],16384);
        if (count>0 || child->stream[i].reader<0) *moved=1;
        if (count<0) {
            kill(child->process,SIGKILL);
            for (int k=0; k<2; ++k) uni_child_close(&child->stream[k].reader);
            uni_child_reap(child,&status);
            ended=-1;
        }
    }
#endif
    (void)moved;
    if (!ended) return 0;
    *result=ended<0 || uni_child_collect(child)<0 ? -1 : WIFEXITED(status) ? WEXITSTATUS(status) : 128+WTERMSIG(status);
    return 1;
}

/* At most delay ms. On Linux output, and most ends, wake it earlier. */
static void uni_child_sleep(uni_u8 *slots, uni_u64 room, int delay) {
#ifdef __linux__
    struct pollfd fds[128];
    nfds_t used=0;
    for (uni_u64 at=0; at<room && used+2<=128; at+=UNI_CHILD_SLOT) {
        uni_child child;
        memcpy(&child,slots+at,sizeof child);
        for (int i=0; i<2; ++i)
            if (child.stream[i].reader>=0) fds[used++]=(struct pollfd){child.stream[i].reader,POLLIN,0};
    }
    if (used && (poll(fds,used,delay)>=0 || errno==EINTR)) return;
#endif
    (void)slots; (void)room;
    struct timespec nap={0,delay*1000000L};
    nanosleep(&nap,NULL);
}

static void uni_child_kill(uni_child *child) {
    if (child->process>0) kill(child->process,SIGKILL);
    /* If that was refused, a full pipe must not keep the child for ever. */
    for (int i=0; i<2; ++i) uni_child_close(&child->stream[i].reader);
}

static void uni_child_end(uni_child *child) {
    int status;
    if (child->process>0) uni_child_reap(child,&status);
}

#else
typedef struct {
    struct { int file; } stream[2];
    HANDLE process;
} uni_child;

static void uni_child_close(int *handle) {
    if (*handle>=0) _close(*handle);
    *handle=-1;
}

static uni_i32 uni_child_begin(uni_child *child, const uni_u8 *words, uni_u64 length, uni_u64 limit) {
    /* The names of the files that run side by side differ by this number. */
    static volatile LONG launches;
    unsigned number=2u*(unsigned)InterlockedIncrement(&launches)+1;
    (void)limit;
    child->stream[0].file=child->stream[1].file=-1;
    child->process=NULL;
    if (length>3*UNI_PROCESS_LINE_UNITS) return -1;
    uni_process_workspace *work=malloc(sizeof *work);
    if (!work) return -1;
    HANDLE empty=INVALID_HANDLE_VALUE;
    int result=-1;
    if (!uni_process_windows_command(words,(size_t)length,work->words,UNI_PROCESS_LINE_UNITS,
                                     work->line,UNI_PROCESS_LINE_UNITS)) goto done;
    result=uni_process_resolve(work);
    if (result) goto done;
    result=-1;
    empty=CreateFileW(L"NUL",GENERIC_READ,FILE_SHARE_READ|FILE_SHARE_WRITE,NULL,OPEN_EXISTING,0,NULL);
    if (empty==INVALID_HANDLE_VALUE) goto done;
    for (unsigned i=0; i<2; ++i) {
        child->stream[i].file=uni_process_capture(work,number+i);
        if (child->stream[i].file<0) goto done;
    }
    HANDLE streams[3]={empty,(HANDLE)_get_osfhandle(child->stream[0].file),(HANDLE)_get_osfhandle(child->stream[1].file)};
    child->process=uni_process_windows_spawn(work->absolute,(WCHAR *)work->line,streams);
    result=child->process ? 0 : uni_process_windows_error(GetLastError());
done:
    if (empty!=INVALID_HANDLE_VALUE) CloseHandle(empty);
    if (result) for (int i=0; i<2; ++i) uni_child_close(&child->stream[i].file);
    free(work);
    return result;
}

static int uni_child_ask(uni_child *child, uni_i32 *result, int *moved) {
    DWORD code=0, state=WaitForSingleObject(child->process,0);
    (void)moved;
    if (state==WAIT_TIMEOUT) return 0;
    int failed=state!=WAIT_OBJECT_0 || !GetExitCodeProcess(child->process,&code) || code>0x7fffffff;
    CloseHandle(child->process);
    child->process=NULL;
    for (int i=0; i<2; ++i) if (_lseeki64(child->stream[i].file,0,SEEK_SET)<0) failed=1;
    *result=failed ? -1 : (uni_i32)code;
    return 1;
}

/* An end among the first 64 children wakes it at once. */
static void uni_child_sleep(uni_u8 *slots, uni_u64 room, int delay) {
    HANDLE running[MAXIMUM_WAIT_OBJECTS];
    DWORD used=0;
    for (uni_u64 at=0; at<room && used<MAXIMUM_WAIT_OBJECTS; at+=UNI_CHILD_SLOT) {
        uni_child child;
        memcpy(&child,slots+at,sizeof child);
        running[used++]=child.process;
    }
    if (WaitForMultipleObjects(used,running,FALSE,(DWORD)delay)==WAIT_FAILED) Sleep((DWORD)delay);
}

static void uni_child_kill(uni_child *child) {
    if (child->process) TerminateProcess(child->process,1);
}

static void uni_child_end(uni_child *child) {
    if (!child->process) return;
    WaitForSingleObject(child->process,INFINITE);
    CloseHandle(child->process);
    child->process=NULL;
}

#endif
typedef char uni_child_fits[sizeof(uni_child)<=56 ? 1 : -1];

/* 0 when it runs, or as uni_process_run: -4 not found, -5 refused, -1 failed. */
static uni_i32 uni_process_start(const uni_u8 *words, uni_u64 length, uni_u8 *slot, uni_u64 room) {
    uni_child child;
    uni_u64 limit=0;
    if (room!=UNI_CHILD_SLOT || !length || words[length-1]) return -1;
    if (!words[0]) return -4;
    for (int i=71; i>=64; --i) limit=(limit<<8)|slot[i];
    memset(&child,0,sizeof child);
    uni_i32 result=uni_child_begin(&child,words,length,limit);
    if (!result) memcpy(slot,&child,sizeof child);
    return result;
}

/* The number of the first slot whose child has ended; that child is reaped. */
static uni_i32 uni_process_wait_any(uni_u8 *slots, uni_u64 room) {
    if (!room || room%UNI_CHILD_SLOT || room/UNI_CHILD_SLOT>0x7fffffff) return -1;
    for (int delay=1;;) {
        int moved=0;
        for (uni_u64 at=0; at<room; at+=UNI_CHILD_SLOT) {
            uni_child child;
            uni_i32 status=0;
            memcpy(&child,slots+at,sizeof child);
            int ended=uni_child_ask(&child,&status,&moved);
            if (ended) {
                for (int i=0; i<2 && status<0; ++i) uni_child_close(&child.stream[i].file);
                memset(slots+at,0,56);
                for (int i=0; i<4; ++i) {
                    slots[at+i]=(uni_u8)((unsigned)child.stream[0].file>>(8*i));
                    slots[at+4+i]=(uni_u8)((unsigned)child.stream[1].file>>(8*i));
                    slots[at+40+i]=(uni_u8)((unsigned)status>>(8*i));
                }
                return (uni_i32)(at/UNI_CHILD_SLOT);
            }
            memcpy(slots+at,&child,sizeof child);
        }
        if (moved) { delay=1; continue; }
        uni_child_sleep(slots,room,delay);
        if (delay<16) delay*=2;
    }
}

/* Kill all of them first, then reap each and close what it held. */
static uni_i32 uni_process_stop(uni_u8 *slots, uni_u64 room) {
    for (int turn=0; turn<2; ++turn) {
        for (uni_u64 at=0; at+UNI_CHILD_SLOT<=room; at+=UNI_CHILD_SLOT) {
            uni_child child;
            memcpy(&child,slots+at,sizeof child);
            if (!turn) uni_child_kill(&child);
            else {
                uni_child_end(&child);
                for (int i=0; i<2; ++i) uni_child_close(&child.stream[i].file);
            }
            memcpy(slots+at,&child,sizeof child);
        }
    }
    return 0;
}
