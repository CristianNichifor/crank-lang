#include "module.h"
#include "service.h"
#include <stdlib.h>
#include <string.h>

// The transport calls this only with one complete, length-delimited request.
// Neither worker retains these buffers after returning.
int handle_request(const char *request, size_t length, char *out, size_t capacity) {
    const uint8_t *raw = (const uint8_t *)request;
    int route = reactor_route(raw, length);
    if (route < 0) return 0;
    size_t i = 0;
    while (i + 4 <= length && memcmp(raw + i, "\r\n\r\n", 4)) ++i;
    if (i + 4 > length) return 0;
    i += 4;
    int valid = i != length && reactor_json(raw + i, length - i);
    char *body = malloc(capacity);
    if (!body) return 0;
    int status = 0;
    int n = serve((char *)request, length, route, valid, body, capacity, &status);
    size_t written = n < 0 ? 0 : reactor_response(status, (uint8_t *)body, n,
                                                 (uint8_t *)out, capacity);
    free(body);
    return (int)written;
}
