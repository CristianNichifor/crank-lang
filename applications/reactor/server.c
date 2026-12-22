// Linux HTTP/1.1 host. The reactor owns all sockets. A worker exclusively
// owns one complete request until it publishes its reply to the done queue.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <limits.h>
#include <netdb.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <time.h>
#include <unistd.h>

extern int handle_request(const char *request, size_t length, char *out, size_t capacity);

enum {
    HEADER = 16384, BODY = 16384, INPUT = HEADER + BODY, OUTPUT = 1 << 20,
    INPUT_POOL = 256 << 20, MAX_CLIENTS = 3000000, IDLE = 90,
    MAX_THREADS = 256, BATCH = 256,
};

typedef struct client Client;
struct client {
    Client *prev, *next;
    int fd;
    bool close_after, admitted;
    time_t expires;
    char *input, *output;
    size_t capacity, used, scanned, frame, size, sent;
};

static int poller, wakeup;
static Client listeners[2], notification;
static Client *oldest, *newest;
static size_t input_bytes, clients, slots, limit;
static volatile sig_atomic_t quitting;

// The number of admitted jobs includes queued requests, active workers,
// completed responses and clients blocked in send. Slow readers cannot
// cause the completed response queue to grow beyond this bound.
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t available = PTHREAD_COND_INITIALIZER;
static Client *first, *last, *done;
static bool stopping;

static void stop(int unused) {
    (void)unused;
    quitting = 1;
}

static void *worker(void *unused) {
    (void)unused;
    char *scratch = malloc(OUTPUT);
    for (;;) {
        pthread_mutex_lock(&lock);
        while (!first && !stopping) pthread_cond_wait(&available, &lock);
        if (stopping) {
            pthread_mutex_unlock(&lock);
            break;
        }
        Client *c = first;
        if (!(first = c->next)) last = NULL;
        pthread_mutex_unlock(&lock);

        int n = scratch ? handle_request(c->input, c->frame, scratch, OUTPUT) : 0;
        if (n > 0 && n <= OUTPUT && (c->output = malloc((size_t)n))) {
            memcpy(c->output, scratch, (size_t)n);
            c->size = (size_t)n;
        }
        pthread_mutex_lock(&lock);
        c->next = done;
        done = c;
        pthread_mutex_unlock(&lock);

        uint64_t one = 1;
        while (write(wakeup, &one, sizeof one) < 0 && errno == EINTR) {}
    }
    free(scratch);
    return NULL;
}

static bool watch(Client *c, int operation, uint32_t events) {
    struct epoll_event event = {.events = events, .data.ptr = c};
    return epoll_ctl(poller, operation, c->fd, &event) == 0;
}

static void unlink_idle(Client *c) {
    if (c->prev) c->prev->next = c->next;
    else oldest = c->next;
    if (c->next) c->next->prev = c->prev;
    else newest = c->prev;
    c->prev = c->next = NULL;
}

static void release(Client *c) {
    clients--;
    if (c->admitted) slots--;
    input_bytes -= c->capacity;
    close(c->fd);
    free(c->input);
    free(c->output);
    free(c);
}

// Clients occur on exactly one of the idle list, work queue, workers,
// or done list. Only idle clients have armed one-shot epoll interest.
static void arm(Client *c, int operation, uint32_t events) {
    if (!watch(c, operation, events | EPOLLONESHOT)) {
        release(c);
        return;
    }
    c->expires = time(NULL) + IDLE;
    c->prev = newest;
    if (newest) newest->next = c;
    else oldest = c;
    newest = c;
}

static bool equal(const char *s, size_t n, const char *literal) {
    return n == strlen(literal) && !strncasecmp(s, literal, n);
}

static bool token(unsigned char b) {
    return (b >= '0' && b <= '9') || (b >= 'A' && b <= 'Z') ||
           (b >= 'a' && b <= 'z') || (b && strchr("!#$%&'*+-.^_`|~", b));
}

static bool space(char c) {
    return c == ' ' || c == '\t';
}

// Accept a single unambiguous length. Unsupported transfer coding,
// folded headers and protocol upgrades terminate the connection.
static bool headers(Client *c, size_t end) {
    const char *p = c->input, *finish = p + end - 2;
    const char *line = memmem(p, finish - p, "\r\n", 2);
    if (!line || line == p) return false;
    const char *method = p;
    while (p < line && token(*p)) p++;
    if (p == method || p == line || *p++ != ' ' || p == line || *p != '/') return false;
    while (p < line && *p > 32 && *p < 127) p++;
    if (line - p != 9 || memcmp(p, " HTTP/1.1", 9)) return false;
    bool host = false, length = false;
    size_t body = 0;
    for (p = line + 2; p < finish; p = line + 2) {
        line = memmem(p, finish - p, "\r\n", 2);
        if (!line || line == p) return false;
        const char *key = p;
        while (p < line && token(*p)) p++;
        size_t n = p - key;
        if (!n || p == line || *p++ != ':') return false;
        while (p < line && space(*p)) p++;
        const char *endval = line;
        while (endval > p && space(endval[-1])) endval--;
        for (const char *v = p; v < endval; v++) {
            if (((unsigned char)*v < 32 && *v != '\t') || *v == 127) return false;
        }
        if (equal(key, n, "Host")) {
            if (host || p == endval) return false;
            host = true;
        } else if (equal(key, n, "Content-Length")) {
            if (length || p == endval) return false;
            length = true;
            for (; p < endval; p++) {
                if (*p < '0' || *p > '9') return false;
                body = body * 10 + (size_t)(*p - '0');
                if (body > BODY) return false;
            }
        } else if (equal(key, n, "Transfer-Encoding") || equal(key, n, "Upgrade") ||
                   equal(key, n, "Expect")) {
            return false;
        } else if (equal(key, n, "Connection")) {
            while (p < endval) {
                while (p < endval && space(*p)) p++;
                const char *start = p;
                while (p < endval && token(*p)) p++;
                if (p == start) return false;
                if (equal(start, p - start, "close")) c->close_after = true;
                while (p < endval && space(*p)) p++;
                if (p < endval && *p++ != ',') return false;
            }
        }
    }
    c->frame = end + body;
    return host;
}

static void reject(Client *c, bool busy) {
    static const char bad[] = "HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
    static const char full[] = "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
    const char *reply = busy ? full : bad;
    c->output = strdup(reply);
    if (!c->output) { release(c); return; }
    c->size = strlen(reply);
    c->close_after = true;
    arm(c, EPOLL_CTL_MOD, EPOLLOUT);
}

static void receive_request(Client *c) {
    for (;;) {
        if (!c->frame && c->used >= 4) {
            char *end = memmem(c->input + c->scanned, c->used - c->scanned, "\r\n\r\n", 4);
            if (end) {
                size_t len = (size_t)(end - c->input) + 4;
                if (len > HEADER || !headers(c, len)) { reject(c, false); return; }
            } else if (c->used >= HEADER) {
                reject(c, false);
                return;
            }
            c->scanned = c->used - 3;
        }
        if (c->frame && c->used >= c->frame) {
            if (slots == limit) { reject(c, true); return; }
            slots++;
            c->admitted = true;
            pthread_mutex_lock(&lock);
            if (last) last->next = c;
            else first = c;
            last = c;
            pthread_cond_signal(&available);
            pthread_mutex_unlock(&lock);
            return;
        }
        char chunk[4096];
        size_t room = INPUT - c->used;
        ssize_t got = recv(c->fd, chunk, room < sizeof chunk ? room : sizeof chunk, 0);
        if (got < 0 && errno == EINTR) continue;
        if (got < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            arm(c, EPOLL_CTL_MOD, EPOLLIN);
            return;
        }
        if (got <= 0) { release(c); return; }
        size_t needed = c->used + (size_t)got;
        if (needed > c->capacity) {
            size_t cap = c->capacity ? c->capacity * 2 : 512;
            if (cap < needed) cap = needed;
            if (cap > INPUT) cap = INPUT;
            size_t extra = cap - c->capacity;
            if (input_bytes + extra > INPUT_POOL) { reject(c, true); return; }
            char *buffer = realloc(c->input, cap);
            if (!buffer) { release(c); return; }
            c->input = buffer;
            c->capacity = cap;
            input_bytes += extra;
        }
        memcpy(c->input + c->used, chunk, (size_t)got);
        c->used = needed;
    }
}

static void send_response(Client *c) {
    while (c->sent < c->size) {
        ssize_t n = send(c->fd, c->output + c->sent, c->size - c->sent, MSG_NOSIGNAL);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            arm(c, EPOLL_CTL_MOD, EPOLLOUT);
            return;
        }
        if (n <= 0) { release(c); return; }
        c->sent += (size_t)n;
    }
    if (!c->size || c->close_after) { release(c); return; }
    free(c->output);
    c->output = NULL;
    c->size = c->sent = 0;
    c->admitted = false;
    slots--;
    c->used -= c->frame;
    if (c->used) memmove(c->input, c->input + c->frame, c->used);
    else {
        free(c->input);
        c->input = NULL;
        input_bytes -= c->capacity;
        c->capacity = 0;
    }
    c->scanned = c->frame = 0;
    if (c->used) receive_request(c);
    else arm(c, EPOLL_CTL_MOD, EPOLLIN);
}

static void complete(void) {
    uint64_t count;
    while (read(wakeup, &count, sizeof count) < 0 && errno == EINTR) {}
    pthread_mutex_lock(&lock);
    Client *c = done;
    done = NULL;
    pthread_mutex_unlock(&lock);
    while (c) {
        Client *next = c->next;
        c->next = NULL;
        send_response(c);
        c = next;
    }
}

static void accept_batch(int fd) {
    for (int i = 0; i < BATCH; i++) {
        int peer = accept4(fd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
        if (peer < 0) break;
        if (clients == MAX_CLIENTS) { close(peer); continue; }
        Client *c = calloc(1, sizeof *c);
        if (!c) { close(peer); continue; }
        clients++;
        c->fd = peer;
        arm(c, EPOLL_CTL_ADD, EPOLLIN);
    }
}

static bool listen_on(Client *listener, const char *host, const char *port) {
    struct addrinfo hints = {.ai_family = AF_UNSPEC, .ai_socktype = SOCK_STREAM,
                             .ai_flags = AI_NUMERICSERV};
    struct addrinfo *addresses;
    if (getaddrinfo(host, port, &hints, &addresses)) return false;
    bool ok = false;
    for (struct addrinfo *a = addresses; a; a = a->ai_next) {
        int fd = socket(a->ai_family, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
        if (fd < 0) continue;
        int one = 1;
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
        listener->fd = fd;
        if (!bind(fd, a->ai_addr, a->ai_addrlen) && !listen(fd, SOMAXCONN)
                && watch(listener, EPOLL_CTL_ADD, EPOLLIN)) {
            ok = true;
            break;
        }
        close(fd);
    }
    freeaddrinfo(addresses);
    return ok;
}

static int setting(const char *name, int fallback, int maximum) {
    const char *value = getenv(name);
    if (!value) return fallback;
    char *end;
    long n = strtol(value, &end, 10);
    if (*end || n < 1 || n > maximum) {
        fprintf(stderr, "%s must be between 1 and %d\n", name, maximum);
        exit(EXIT_FAILURE);
    }
    return (int)n;
}

int main(void) {
    int workers = setting("WORKERS", 8, MAX_THREADS);
    limit = (size_t)setting("MAX_INFLIGHT", workers < 32 ? 128 : workers * 4, 1024);
    const char *host = getenv("HOST"), *port = getenv("PORT"), *extra = getenv("EXTRA_PORT");
    if (!host) host = "127.0.0.1";
    if (!port) port = "8080";
    struct sigaction action = {.sa_handler = stop};
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGTERM, &action, NULL) || sigaction(SIGINT, &action, NULL)) return 1;
    poller = epoll_create1(EPOLL_CLOEXEC);
    notification.fd = wakeup = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (poller < 0 || wakeup < 0 || !watch(&notification, EPOLL_CTL_ADD, EPOLLIN)
            || !listen_on(&listeners[0], host, port)
            || (extra && !listen_on(&listeners[1], host, extra))) {
        fprintf(stderr, "cannot start HTTP listeners or epoll\n");
        return 1;
    }

    int started = 0, status = 0;
    pthread_t threads[MAX_THREADS];
    while (started < workers) {
        if (pthread_create(&threads[started], NULL, worker, NULL)) {
            fprintf(stderr, "cannot start workers\n");
            status = 1;
            break;
        }
        started++;
    }
    while (!quitting && !status) {
        struct epoll_event events[BATCH];
        int n = epoll_wait(poller, events, BATCH, 1000);
        if (n < 0 && errno != EINTR) { status = 1; break; }
        for (int i = 0; i < n; i++) {
            Client *c = events[i].data.ptr;
            if (c == &notification) complete();
            else if (c == listeners || c == listeners + 1) accept_batch(c->fd);
            else {
                unlink_idle(c);
                if (events[i].events & EPOLLERR) release(c);
                else if (c->output) send_response(c);
                else receive_request(c);
            }
        }
        // Expire only after draining all event pointers from this batch.
        time_t now = time(NULL);
        while (oldest && oldest->expires <= now) {
            Client *c = oldest;
            unlink_idle(c);
            release(c);
        }
    }

    close(listeners[0].fd);
    if (extra) close(listeners[1].fd);
    pthread_mutex_lock(&lock);
    stopping = true;
    pthread_cond_broadcast(&available);
    pthread_mutex_unlock(&lock);
    for (int i = 0; i < started; i++) pthread_join(threads[i], NULL);
    Client *lists[] = {oldest, first, done};
    for (size_t i = 0; i < sizeof lists / sizeof *lists; i++) {
        for (Client *c = lists[i]; c;) {
            Client *next = c->next;
            release(c);
            c = next;
        }
    }
    close(wakeup);
    close(poller);
    return status;
}
