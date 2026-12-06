#include <stdint.h>

static int32_t events;

void record_event(int32_t value) {
    events = events * 10 + value;
}

int32_t event_state(void) {
    return events;
}
