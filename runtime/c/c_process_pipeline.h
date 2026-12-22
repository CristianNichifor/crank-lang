/* Included after c_process_runtime.h for two-stage Linux pipelines. */
#ifdef __linux__
#include <sys/socket.h>

static int uni_pipeline_launch(pid_t *pid, const uni_u8 *words, uni_u64 len, int in, int out, int err) {
    size_t count=0;
    for (uni_u64 i=0; i<len; ++i) count+=words[i]==0;
    char **argv=malloc((count+1)*sizeof *argv);
    if (!argv) return -1;
    for (size_t i=0, at=0; i<count; ++i) {
        argv[i]=(char *)words+at;
        at+=strlen(argv[i])+1;
    }
    argv[count]=NULL;
    posix_spawn_file_actions_t actions;
    int cause=posix_spawn_file_actions_init(&actions);
    if (!cause) {
        cause=posix_spawn_file_actions_adddup2(&actions,in,0);
        if (!cause) cause=posix_spawn_file_actions_adddup2(&actions,out,1);
        if (!cause) cause=posix_spawn_file_actions_adddup2(&actions,err,2);
        if (!cause) cause=posix_spawnp(pid,argv[0],&actions,NULL,argv,environ);
        posix_spawn_file_actions_destroy(&actions);
    }
    free(argv);
    if (!cause) return 0;
    *pid=-1;
    return cause==ENOENT || cause==ENOTDIR ? -4 : cause==EACCES || cause==EPERM ? -5 : -1;
}

static int uni_pipeline_close(int *fd) {
    int value=*fd;
    *fd=-1;
    return value<0 ? 0 : close(value);
}

static int uni_pipeline_wait(pid_t pid[2], int status[2], uni_process_stream pair[2],
                             int *feed, const uni_u8 *input, uni_u64 size, uni_u64 budget) {
    uni_u64 start, now;
    if (uni_process_now(&start)<0) return -1;
    for (;;) {
        for (int i=0; i<2; ++i) if (pid[i]>0) {
            pid_t ready=waitpid(pid[i],status+i,WNOHANG);
            if (ready>0) pid[i]=-1;
            if (ready<0 && errno!=EINTR) {
                if (errno==ECHILD) pid[i]=-1;
                return -1;
            }
        }
        if (pid[0]<0 && pid[1]<0) return uni_process_finish(pair);
        if (uni_process_now(&now)<0 || now<start) return -1;
        if (now-start>=budget) return -6;
        uni_u64 left=(budget-(now-start)+999999)/1000000;
        if (!size && uni_pipeline_close(feed)<0) return -1;
        struct pollfd fds[3]={{pair[0].reader,POLLIN,0},{pair[1].reader,POLLIN,0},{*feed,POLLOUT,0}};
        if (poll(fds,3,left<16 ? (int)left : 16)<0) {
            if (errno==EINTR) continue;
            return -1;
        }
        for (int i=0; i<2; ++i)
            if (fds[i].revents && uni_process_chunk(pair+i,16384)<0) return -1;
        if (fds[2].revents) {
            /* A child may close stdin at any time. Never signal the caller. */
            ssize_t n=send(*feed,input,size<16384 ? size : 16384,MSG_DONTWAIT|MSG_NOSIGNAL);
            if (n>0) { input+=n; size-=n; }
            else if (n<0 && (errno==EPIPE || errno==ECONNRESET)) size=0;
            else if (!n || (errno!=EAGAIN && errno!=EINTR)) return -1;
        }
    }
}

static int uni_pipeline_status(int status) {
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128+WTERMSIG(status);
}
#endif

static uni_i32 uni_process_pipeline(const uni_u8 *first, uni_u64 a, const uni_u8 *second, uni_u64 b,
                                    const uni_u8 *input, uni_u64 size, uni_u8 *handles, uni_u64 room) {
#ifndef __linux__
    (void)first; (void)a; (void)second; (void)b; (void)input; (void)size; (void)handles; (void)room;
    return -1;
#else
    if (room!=20 || !a || !b || a>(1u<<30) || b>(1u<<30) ||
        first[a-1] || second[b-1] || (handles[11]&128)) return -1;
    if (!first[0] || !second[0]) return -4;
    uni_u64 budget=0, limit=0;
    for (int i=11; i>=8; --i) budget=(budget<<8)|handles[i];
    for (int i=19; i>=12; --i) limit=(limit<<8)|handles[i];
    if (limit==(uni_u64)-1) return -1;
    uni_process_stream pair[2]={{-1,-1,-1,limit+1},{-1,-1,-1,limit+1}};
    int source[2]={-1,-1}, link[2]={-1,-1}, status[2]={0,0}, result=-1;
    pid_t pid[2]={-1,-1};
    for (int i=0; i<2; ++i) {
        pair[i].file=uni_process_capture();
        if (pair[i].file<0 || uni_process_pipe(pair+i)<0) goto cleanup;
    }
    if (socketpair(AF_UNIX,SOCK_STREAM|SOCK_CLOEXEC,0,source)<0 ||
        pipe2(link,O_CLOEXEC)<0) goto cleanup;
    source[0]=uni_file_above(source[0]);
    link[0]=uni_file_above(link[0]);
    link[1]=uni_file_above(link[1]);
    if (source[0]<0 || link[0]<0 || link[1]<0) goto cleanup;
    result=uni_pipeline_launch(pid,first,a,source[0],link[1],pair[1].writer);
    if (!result) result=uni_pipeline_launch(pid+1,second,b,link[0],pair[0].writer,pair[1].writer);
cleanup:
    /* Release every extra endpoint before waiting so readers see EOF and
       a writer with no consumer sees EPIPE even when the parent is alive. */
    if (uni_pipeline_close(source)<0) result=-1;
    for (int i=0; i<2; ++i) {
        if (uni_pipeline_close(link+i)<0) result=-1;
        if (uni_pipeline_close(&pair[i].writer)<0) result=-1;
    }
    if (!result) result=uni_pipeline_wait(pid,status,pair,source+1,input,size,budget*1000000);
    if (uni_pipeline_close(source+1)<0) result=-1;
    if (uni_process_close_readers(pair)<0) result=-1;
    for (int i=0; i<2; ++i)
        if (pid[i]>0 && kill(pid[i],SIGKILL)<0 && errno!=ESRCH) result=-1;
    for (int i=0; i<2; ++i) if (pid[i]>0)
        while (waitpid(pid[i],NULL,0)<0) if (errno!=EINTR) { result=-1; break; }
    if (result || lseek(pair[0].file,0,SEEK_SET)<0 || lseek(pair[1].file,0,SEEK_SET)<0) {
        if (!result) result=-1;
        for (int i=0; i<2; ++i) if (uni_pipeline_close(&pair[i].file)<0) result=-1;
        return result;
    }
    uni_process_word(handles,pair[0].file);
    uni_process_word(handles+4,pair[1].file);
    uni_process_word(handles+8,uni_pipeline_status(status[0]));
    return uni_pipeline_status(status[1]);
#endif
}
