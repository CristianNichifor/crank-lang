/* core:process, emitted only for programs that run another one. posix_spawnp
   starts the child; its stdout and stderr go to unlinked temporary files, read
   back after it ends, so no full pipe can stall it. Native only: a Wasm build of
   a program that imports core:process is E209 before any C is compiled. */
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
/* words: the program and each argument, ended by a zero byte. handles gets the
   two handles of the captured output; the result is the exit status, 128 and the
   signal, or a negative status: -4 not found, -5 permission denied, -1 failed. */
static uni_i32 uni_process_run(const uni_u8 *words, uni_u64 length, uni_u8 *handles, uni_u64 room) {
    if (room<8 || length==0 || length>(1u<<30) || words[length-1]!=0) return -1;
    if (words[0]==0) return -4;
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
    if (!cause) while (waitpid(child,&status,0)<0) if (errno!=EINTR) { cause=-1; break; }
    if (cause || lseek(out,0,SEEK_SET)<0 || lseek(err,0,SEEK_SET)<0) {
        if (out>=0) close(out);
        if (err>=0) close(err);
        return cause==ENOENT || cause==ENOTDIR ? -4 : cause==EACCES || cause==EPERM ? -5 : -1;
    }
    uni_process_word(handles,out);
    uni_process_word(handles+4,err);
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128+WTERMSIG(status);
}
