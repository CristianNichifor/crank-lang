#include "promotion.h"

const Packet *packet_ref(void) {
    static const Packet two = { 2 };
    return &two;
}

unsigned long packet_read(const Packet *p) { return p->count; }
unsigned long packet_take(Packet p) { return p.count; }
