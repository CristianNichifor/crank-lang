#include "module.h"
#include "crank_team.h"
#include <inttypes.h>
#include <stdio.h>

/* This file only sees the public declarations. Link one implementation. */
static int batches(crank_team *team, void *context) {
    int64_t *sum = context;
    const int32_t first[] = {2, 3}, second[] = {4, 5};
    crank_team_ticket ticket;
    crank_team_results results;
    if (!crank_team_submit(team, first, 2, &ticket)) return 1;
    /* The owner can do independent work here. */
    if (!crank_team_join(team, ticket, &results)) return 2;
    for (unsigned i = 0; i < results.count; ++i) {
        if (results.slots[i].cancelled || results.slots[i].error) return 3;
        *sum += results.slots[i].value;
    }
    if (!crank_team_submit(team, second, 2, &ticket)) return 4;
    /* Returning delivers the last batch through the scope's tail output. */
    return 0;
}

int main(void) {
    crank_team_results tail;
    int64_t sum = 0;
    int status;
    if (!crank_team_scope(4, evaluate, batches, &sum, &status, &tail)) return 1;
    if (status) return status;
    for (unsigned i = 0; i < tail.count; ++i) {
        if (tail.slots[i].cancelled || tail.slots[i].error) return 5;
        sum += tail.slots[i].value;
    }
    printf("%" PRId64 "\n", sum);
    return 0;
}
