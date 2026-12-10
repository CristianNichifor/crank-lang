/* Sample user-space instruction addresses of one program run (perf_event_open).

   isample OUT PERIOD PROGRAM [ARGS...]

   Every PERIOD retired user-space instructions the kernel records the
   instruction pointer. OUT receives "map START LENGTH PGOFF PATH" lines for
   executable mappings, "ip ADDRESS" lines (hex) for samples, then "lost N" and
   "throttled N" (records the kernel dropped, and times it throttled sampling
   because the rate passed kernel.perf_event_max_sample_rate), or "error reason" when the counter cannot be opened (the
   child is then not run). Exit status as tools/icount.c: the child's status,
   128+signal when it was killed, 125 when sampling is unavailable. */
#define _GNU_SOURCE
#include <errno.h>
#include <linux/perf_event.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

#define PAGES 256

static uint64_t tail_pos;
static uint64_t lost;
static uint64_t throttled;

static void drain(struct perf_event_mmap_page *meta, FILE *out) {
    char *data = (char *)meta + sysconf(_SC_PAGESIZE);
    uint64_t size = (uint64_t)PAGES * sysconf(_SC_PAGESIZE);
    uint64_t head = __atomic_load_n(&meta->data_head, __ATOMIC_ACQUIRE);
    char record[8192];
    while (tail_pos < head) {
        struct perf_event_header header;
        for (size_t i = 0; i < sizeof header; i++) ((char *)&header)[i] = data[(tail_pos + i) % size];
        if (header.size < sizeof header) break;
        size_t length = header.size < sizeof record ? header.size : sizeof record;
        for (size_t i = 0; i < length; i++) record[i] = data[(tail_pos + i) % size];
        if (header.type == PERF_RECORD_SAMPLE) {
            uint64_t ip;
            memcpy(&ip, record + sizeof header, 8);
            fprintf(out, "ip %llx\n", (unsigned long long)ip);
        } else if (header.type == PERF_RECORD_MMAP) {
            /* pid, tid, addr, len, pgoff, filename */
            uint64_t addr, len, pgoff;
            memcpy(&addr, record + sizeof header + 8, 8);
            memcpy(&len, record + sizeof header + 16, 8);
            memcpy(&pgoff, record + sizeof header + 24, 8);
            record[length - 1] = 0;
            fprintf(out, "map %llx %llx %llx %s\n", (unsigned long long)addr, (unsigned long long)len,
                    (unsigned long long)pgoff, record + sizeof header + 32);
        } else if (header.type == PERF_RECORD_THROTTLE) {
            throttled++;
        } else if (header.type == PERF_RECORD_LOST) {
            uint64_t count;
            memcpy(&count, record + sizeof header + 8, 8);
            lost += count;
        }
        tail_pos += header.size;
    }
    __atomic_store_n(&meta->data_tail, tail_pos, __ATOMIC_RELEASE);
}

int main(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "usage: isample OUT PERIOD PROGRAM [ARGS...]\n");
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
        char go;
        close(gate[1]);
        if (read(gate[0], &go, 1) != 1) _exit(125);
        execv(argv[3], argv + 3);
        _exit(126);
    }
    close(gate[0]);
    struct perf_event_attr attr;
    memset(&attr, 0, sizeof attr);
    attr.type = PERF_TYPE_HARDWARE;
    attr.size = sizeof attr;
    attr.config = PERF_COUNT_HW_INSTRUCTIONS;
    attr.sample_period = strtoull(argv[2], 0, 10);
    attr.sample_type = PERF_SAMPLE_IP;
    attr.disabled = 1;
    attr.enable_on_exec = 1;
    attr.exclude_kernel = 1;
    attr.exclude_hv = 1;
    attr.mmap = 1;
    attr.inherit = 0;
    attr.wakeup_events = 1;
    attr.precise_ip = 0;
    int fd = (int)syscall(SYS_perf_event_open, &attr, child, -1, -1, 0);
    struct perf_event_mmap_page *meta = MAP_FAILED;
    if (fd >= 0)
        meta = mmap(0, (PAGES + 1) * sysconf(_SC_PAGESIZE), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (fd < 0 || meta == MAP_FAILED) {
        fprintf(out, "error %s: %s\n", fd < 0 ? "perf_event_open" : "mmap", strerror(errno));
        fclose(out);
        kill(child, SIGKILL);
        waitpid(child, 0, 0);
        return 125;
    }
    if (write(gate[1], "x", 1) != 1) return 2;
    close(gate[1]);
    int status = 0;
    for (;;) {
        pid_t done = waitpid(child, &status, WNOHANG);
        drain(meta, out);
        if (done == child) break;
        usleep(200);
    }
    drain(meta, out);
    fprintf(out, "lost %llu\nthrottled %llu\n", (unsigned long long)lost, (unsigned long long)throttled);
    fclose(out);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return WEXITSTATUS(status);
}
