/* Which peers the ranges of a listener hold (runtime/c/c_listener_runtime.h).
   Arguments: the width of the listener's addresses, then ranges, then "--",
   then peers. One line for each peer. No socket is opened. */
#define _DEFAULT_SOURCE 1
#include <stdint.h>
#include <stdio.h>
typedef uint64_t uni_u64;
#define UNI_RUNTIME_STORAGE static __attribute__((unused))
#define UNI_RUNTIME_INIT(...) __VA_ARGS__
#include "c_listener_runtime.h"

int main(int argc, char **argv) {
    int at = 2;
    uni_listen_width = argv[1][0] == '4' ? 4 : 16;
    for (; at < argc && strcmp(argv[at], "--"); ++at) {
        const char *text = argv[at];
        unsigned long bits;
        if (uni_listen_parse(&text, '/', uni_listen_net[uni_listen_ranges]) != uni_listen_width) return 2;
        ++text;
        if (!uni_listen_number(&text, uni_listen_width * 8, &bits) || *text) return 2;
        uni_listen_bits[uni_listen_ranges++] = (unsigned char)bits;
    }
    for (++at; at < argc; ++at) {
        struct sockaddr_storage peer;
        memset(&peer, 0, sizeof peer);
        if (strchr(argv[at], ':')) {
            struct sockaddr_in6 *v6 = (struct sockaddr_in6 *)&peer;
            v6->sin6_family = AF_INET6;
            if (inet_pton(AF_INET6, argv[at], &v6->sin6_addr) != 1) return 3;
        } else {
            struct sockaddr_in *v4 = (struct sockaddr_in *)&peer;
            v4->sin_family = AF_INET;
            if (inet_pton(AF_INET, argv[at], &v4->sin_addr) != 1) return 3;
        }
        printf("%s %s\n", argv[at], uni_listen_allowed(&peer) ? "in" : "out");
    }
    return 0;
}
