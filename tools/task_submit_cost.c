/* Pool submission cost probe for task_forms.TASK_SUBMIT_COST: times
   uni_task_group on trivial tasks against running them inline.
   clang -O2 -pthread -I runtime/c tools/task_submit_cost.c -o task_submit_cost && ./task_submit_cost */
#define UNI_THREADS 4
#include "c_runtime.h"
#include <time.h>
typedef struct { uni_task task; uni_u64 x, result; } frame;
static void work(uni_task *t) { frame *f = (frame *)t; f->result = f->x * 2654435761u; }
static double now(void) { struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts); return ts.tv_sec + ts.tv_nsec * 1e-9; }
int main(int argc, char **argv) {
    int rounds = 200000; uni_u64 sink = 0;
    for (int batch = 2; batch <= 8; batch *= 2) {
        double start = now();
        for (int r = 0; r < rounds; r++) {
            frame frames[8]; uni_task *tasks[8];
            for (int i = 0; i < batch; i++) { frames[i] = (frame){{work, 0}, (uni_u64)(r + i), 0}; tasks[i] = &frames[i].task; }
            uni_task_group(tasks, batch, 1);
            for (int i = 0; i < batch; i++) sink += frames[i].result;
        }
        double pooled = (now() - start) / rounds;
        start = now();
        for (int r = 0; r < rounds; r++) {
            frame frames[8];
            for (int i = 0; i < batch; i++) { frames[i] = (frame){{work, 0}, (uni_u64)(r + i), 0}; work(&frames[i].task); sink += frames[i].result; }
        }
        double inline_ = (now() - start) / rounds;
        printf("batch %d: pooled %.0f ns/group, inline %.1f ns/group, overhead per pooled task %.0f ns\n", batch, pooled * 1e9, inline_ * 1e9, (pooled - inline_) * 1e9 / (batch - 1));
    }
    printf("sink %llu\n", (unsigned long long)sink);
    return 0;
}
