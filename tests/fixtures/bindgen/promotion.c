#include "promotion.h"

const Packet *packet_ref(void) {
    static const Packet two = { 2 };
    return &two;
}

__UINT64_TYPE__ packet_read(const Packet *p) { return p->count; }
__UINT64_TYPE__ packet_take(Packet p) { return p.count; }
