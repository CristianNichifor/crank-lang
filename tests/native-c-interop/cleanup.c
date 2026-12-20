#include <stdint.h>
#include <stddef.h>

static int32_t events;

void record_event(int32_t value) {
    events = events * 10 + value;
}

int32_t event_state(void) {
    return events;
}

void fill_bytes(uint8_t *bytes, size_t length) {
    for (size_t i = 0; i < length; ++i) bytes[i] = 6;
}

uint64_t sum_bytes(const uint8_t *bytes, size_t length) {
    uint64_t sum = 0;
    for (size_t i = 0; i < length; ++i) sum += bytes[i];
    return sum;
}

static uint8_t *saved;
static uint8_t (*transform)(uint8_t);
static int32_t releases;

void register_byte(uint8_t *cell, uint8_t (*callback)(uint8_t)) {
    saved = cell;
    transform = callback;
}

void apply_byte(void) {
    *saved = transform(*saved);
}

void unregister_byte(void) {
    saved = NULL;
    transform = NULL;
    ++releases;
}

int32_t released_bytes(void) {
    return saved || transform ? -1 : releases;
}
