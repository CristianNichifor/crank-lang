#ifndef CRANK_BINDGEN_PROMOTION_H
#define CRANK_BINDGEN_PROMOTION_H

#include "promotion_detail.h"

typedef struct packet Packet;
const Packet *packet_ref(void);
unsigned long packet_read(const Packet *p);
unsigned long packet_take(Packet p);
unsigned long packet_compare(const struct packet *left, struct packet right);
unsigned long envelope_take(struct envelope env);

#endif
