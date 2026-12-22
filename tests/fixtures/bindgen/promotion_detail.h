#ifndef CRANK_BINDGEN_PROMOTION_DETAIL_H
#define CRANK_BINDGEN_PROMOTION_DETAIL_H

struct packet { __UINT64_TYPE__ count; };
struct envelope { struct packet value; unsigned flag : 1; };

#endif
