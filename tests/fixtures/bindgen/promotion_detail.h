#ifndef CRANK_BINDGEN_PROMOTION_DETAIL_H
#define CRANK_BINDGEN_PROMOTION_DETAIL_H

struct packet { unsigned long count; };
struct envelope { struct packet value; unsigned flag : 1; };

#endif
