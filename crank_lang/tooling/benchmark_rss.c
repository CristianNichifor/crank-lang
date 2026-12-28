/* Linux RSS collector: exec this small image, then fork the measured child.
   wait4 usage belongs to that child, not the Python driver's inherited peak. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

int main(int argc, char **argv) {
    /* stdin stdout stderr result timeout command [args...] */
    if (argc < 7) return 125;
    int streams[3];
    for (int i=0;i<3;i++) {
        streams[i]=open(argv[i+1],i ? O_WRONLY|O_CREAT|O_TRUNC : O_RDONLY,0600);
        if (streams[i]<0) return 125;
    }
    int failures[2];
    if (pipe2(failures,O_CLOEXEC)) return 125;
    pid_t pid=fork();
    if (pid<0) return 125;
    if (!pid) {
        close(failures[0]);
        if (setpgid(0,0)) _exit(125);
        for (int i=0;i<3;i++) {
            if (dup2(streams[i],i)<0) _exit(125);
            if (streams[i]>2) close(streams[i]);
        }
        execvp(argv[6],&argv[6]);
        int error=errno;
        (void)write(failures[1],&error,sizeof(error));
        _exit(127);
    }
    close(failures[1]);
    for (int i=0;i<3;i++) close(streams[i]);
    /* The child also sets its group before exec. EACCES means it got there first. */
    if (setpgid(pid,pid) && errno!=EACCES && errno!=ESRCH) {
        kill(pid,SIGKILL); waitpid(pid,NULL,0); return 125;
    }
    int timed_out=0;
    double timeout=strtod(argv[5],NULL);
    if (timeout>=0) {
        int descriptor=(int)syscall(SYS_pidfd_open,pid,0);
        if (descriptor<0) {kill(-pid,SIGKILL);waitpid(pid,NULL,0);return 125;}
        double millis=timeout*1000;
        int duration=millis>=INT_MAX ? INT_MAX : (int)millis+(millis>(int)millis);
        struct pollfd watched={.fd=descriptor,.events=POLLIN};
        int ready;
        do {ready=poll(&watched,1,duration);} while (ready<0 && errno==EINTR);
        close(descriptor);
        if (ready<0) {kill(-pid,SIGKILL);waitpid(pid,NULL,0);return 125;}
        if (!ready) {timed_out=1;kill(-pid,SIGKILL);}
    }
    int status;
    struct rusage usage;
    pid_t waited;
    do {waited=wait4(pid,&status,0,&usage);} while (waited<0 && errno==EINTR);
    if (waited<0) return 125;
    int launch_error=0;
    ssize_t count=read(failures[0],&launch_error,sizeof(launch_error));
    close(failures[0]);
    FILE *result=fopen(argv[4],"w");
    if (!result) return 125;
    if (count==sizeof(launch_error)) {
        fprintf(result,"{\"launch_error\":%d}",launch_error);
    } else {
        int code=WIFEXITED(status) ? WEXITSTATUS(status) : -WTERMSIG(status);
        fprintf(result,"{\"returncode\":%d,\"peak_rss_kib\":%ld,\"timed_out\":%s,"
                       "\"usage\":{\"user_cpu_us\":%lld,\"system_cpu_us\":%lld,"
                       "\"voluntary_context_switches\":%ld,\"involuntary_context_switches\":%ld,"
                       "\"minor_page_faults\":%ld,\"major_page_faults\":%ld,"
                       "\"input_blocks\":%ld,\"output_blocks\":%ld}}",
                code,usage.ru_maxrss,timed_out ? "true" : "false",
                usage.ru_utime.tv_sec*1000000LL+usage.ru_utime.tv_usec,
                usage.ru_stime.tv_sec*1000000LL+usage.ru_stime.tv_usec,
                usage.ru_nvcsw,usage.ru_nivcsw,usage.ru_minflt,usage.ru_majflt,
                usage.ru_inblock,usage.ru_oublock);
    }
    return fclose(result) ? 125 : 0;
}
