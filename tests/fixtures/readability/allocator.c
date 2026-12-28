/* Only the ownership key imports these names. Leave runtime allocation alone. */
#include <stdio.h>
#include <stdlib.h>

static unsigned char *live;
static int calls;

unsigned char *trial_allocate(size_t size) {
    ++calls;
    const char *failure = getenv("TRIAL_FAILURE");
    if (size != 8 || !failure) exit(90);
    if (failure[0] == '0' + calls) {
        fputs("null\n", stderr);
        return NULL;
    }
    if (live) exit(91);
    live = malloc(size);
    if (!live) exit(92);
    fputs("allocated\n", stderr);
    return live;
}

void trial_release(unsigned char *memory) {
    if (!live || memory != live) exit(93);
    free(live);
    live = NULL;
    fputs("freed\n", stderr);
}
