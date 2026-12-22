#define _GNU_SOURCE
#include <stdio.h>
#include <string.h>
#include <unistd.h>

// Echo payload bytes to check request framing across consecutive calls.
int handle_request(const char *request, size_t length, char *out, size_t capacity) {
    const char *body = memmem(request, length, "\r\n\r\n", 4);
    if (!body) return 0;
    body += 4;
    size_t n = length - (size_t)(body - request);
    int flood = !memcmp(request, "GET /large ", 11);
    if (flood) n = 1000000;
    if (!memcmp(request, "GET /delay ", 11)) usleep(300000);
    int offset = snprintf(out, capacity, "HTTP/1.1 200 OK\r\nContent-Length: %zu\r\n\r\n", n);
    if (offset < 0 || (size_t)offset + n > capacity) return 0;
    if (flood) memset(out + offset, 'x', n);
    else memcpy(out + offset, body, n);
    return offset + (int)n;
}
