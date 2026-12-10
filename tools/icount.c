/* Count user-space events of one program run with perf_event_open.

   icount OUT PROGRAM [ARGS...]

   The child inherits stdin/stdout/stderr; counting starts at its exec and
   covers its threads and children. OUT receives "name value" lines, or
   "error reason" when the instruction counter cannot be opened (the child is
   then not run). Exit status: the child's status, 128+signal when it was
   killed, 125 when counting is unavailable, 126 when the program cannot run. */
#define _GNU_SOURCE
#include <errno.h>
#include <linux/perf_event.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

static const struct { const char *name; uint32_t type; uint64_t config; } EVENTS[] = {
    {"instructions", PERF_TYPE_HARDWARE, PERF_COUNT_HW_INSTRUCTIONS},
    {"branches", PERF_TYPE_HARDWARE, PERF_COUNT_HW_BRANCH_INSTRUCTIONS},
    {"branch-misses", PERF_TYPE_HARDWARE, PERF_COUNT_HW_BRANCH_MISSES},
    {"minor-faults", PERF_TYPE_SOFTWARE, PERF_COUNT_SW_PAGE_FAULTS_MIN},
};
#define NEVENTS (sizeof EVENTS / sizeof EVENTS[0])

int main(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "usage: icount OUT PROGRAM [ARGS...]\n");
        return 2;
    }
    FILE *out = fopen(argv[1], "w");
    if (!out) {
        perror(argv[1]);
        return 2;
    }
    int gate[2];
    if (pipe(gate)) {
        perror("pipe");
        return 2;
    }
    pid_t child = fork();
    if (child < 0) {
        perror("fork");
        return 2;
    }
    if (child == 0) {
        char byte;
        close(gate[1]);
        if (read(gate[0], &byte, 1) != 1) _exit(125);
        close(gate[0]);
        execv(argv[2], argv + 2);
        _exit(126);
    }
    close(gate[0]);
    int fds[NEVENTS], errors[NEVENTS];
    for (size_t i = 0; i < NEVENTS; i++) {
        struct perf_event_attr attr;
        memset(&attr, 0, sizeof attr);
        attr.size = sizeof attr;
        attr.type = EVENTS[i].type;
        attr.config = EVENTS[i].config;
        attr.disabled = 1;
        attr.enable_on_exec = 1;
        attr.inherit = 1;
        attr.exclude_kernel = 1;
        attr.exclude_hv = 1;
        fds[i] = (int)syscall(SYS_perf_event_open, &attr, child, -1, -1, 0);
        errors[i] = fds[i] < 0 ? errno : 0;
    }
    if (fds[0] < 0) {
        fprintf(out, "error perf_event_open(instructions): %s\n", strerror(errors[0]));
        fclose(out);
        kill(child, SIGKILL);
        waitpid(child, NULL, 0);
        return 125;
    }
    if (write(gate[1], "x", 1) != 1) return 2;
    close(gate[1]);
    int status = 0;
    if (waitpid(child, &status, 0) < 0) {
        perror("waitpid");
        return 2;
    }
    for (size_t i = 0; i < NEVENTS; i++) {
        uint64_t value = 0;
        if (fds[i] < 0)
            fprintf(out, "%s unavailable %s\n", EVENTS[i].name, strerror(errors[i]));
        else if (read(fds[i], &value, sizeof value) == (ssize_t)sizeof value)
            fprintf(out, "%s %llu\n", EVENTS[i].name, (unsigned long long)value);
        else
            fprintf(out, "%s unavailable read failed\n", EVENTS[i].name);
    }
    fclose(out);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return WEXITSTATUS(status);
}
