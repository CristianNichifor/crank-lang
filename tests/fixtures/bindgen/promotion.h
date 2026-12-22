#ifndef CRANK_BINDGEN_PROMOTION_H
#define CRANK_BINDGEN_PROMOTION_H

#include "promotion_detail.h"

typedef struct packet Packet;
const Packet *packet_ref(void);
__UINT64_TYPE__ packet_read(const Packet *p);
__UINT64_TYPE__ packet_take(Packet p);
__UINT64_TYPE__ packet_compare(const struct packet *left, struct packet right);
__UINT64_TYPE__ envelope_take(struct envelope env);

#endif
