/* Experimental Windows core:server. Keep the table small because WSAPoll
   examines every watched socket. The launcher passes a socket share pipe
   and an unnamed manual-reset stop event. Neither is a socket number.

   CRANK_SERVE=3,<pipe>,<event>,<places>,<per address>,<port>,<local>,<range>[,...]

   Use the listener's family, endpoint and peer checks. Socket handles
   take a whole word, so the flags get their own word on Windows. */
#ifdef _WIN32
#define UNI_SERVE_START 1
enum {
    uni_serve_most = 512, uni_serve_list = 256, uni_serve_slice = 25,
    uni_serve_head = 8, uni_serve_line = 5,
    uni_serve_reads = 1, uni_serve_writes = 2, uni_serve_live = 4,
    uni_serve_mark = 0, uni_serve_free, uni_serve_stopped, uni_serve_again, uni_serve_cursor,
    uni_serve_name = 0, uni_serve_socket, uni_serve_flags, uni_serve_peer
};

UNI_RUNTIME_STORAGE unsigned uni_serve_stage UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE unsigned uni_serve_places UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE unsigned uni_serve_each UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE HANDLE uni_serve_event UNI_RUNTIME_INIT(= NULL);
UNI_RUNTIME_STORAGE volatile LONG uni_serve_asked UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE PHANDLER_ROUTINE uni_serve_handler UNI_RUNTIME_INIT(= NULL);

static __attribute__((unused)) void uni_serve_start(void) {
    char grant[512];
    DWORD size = GetEnvironmentVariableA("CRANK_SERVE", grant, sizeof grant);
    SetEnvironmentVariableA("CRANK_SERVE", NULL);
    _putenv_s("CRANK_SERVE", "");
    while (GetEnvironmentVariableA("CRANK_SERVE", NULL, 0) > 0) {
        size = 0;
        if (!SetEnvironmentVariableA("CRANK_SERVE", NULL)) break;
    }
    if (!size || size >= sizeof grant) return;
    const char *text = grant;
    unsigned long pipe, event, places, each;
    if (*text++ != '3' || *text++ != ',' ||
        !uni_listen_number(&text, 4294967295UL, &pipe) || !pipe || *text++ != ',' ||
        !uni_listen_number(&text, 4294967295UL, &event) || !event || event == pipe || *text++ != ',') return;
    HANDLE stop = (HANDLE)(uintptr_t)event;
    if (!SetHandleInformation(stop, HANDLE_FLAG_INHERIT, 0)) return;
    SOCKET door = uni_listen_inherited(pipe);
    if (door == INVALID_SOCKET || uni_listen_private(door) || WaitForSingleObject(stop, 0) == WAIT_FAILED ||
        !uni_listen_number(&text, uni_serve_most, &places) || !places || *text++ != ',' ||
        !uni_listen_number(&text, places, &each) || !each || *text++ != ',' ||
        !uni_listen_endpoint(door, text)) {
        if (door != INVALID_SOCKET) {
            uni_listen_shut(door);
            uni_listen_cleanup();
        }
        CloseHandle(stop);
        return;
    }
    uni_listen_door = door;
    uni_serve_event = stop;
    uni_serve_places = (unsigned)places;
    uni_serve_each = (unsigned)each;
    uni_serve_stage = 1;
}

static BOOL WINAPI uni_serve_console(DWORD event) {
    if (event != CTRL_C_EVENT && event != CTRL_BREAK_EVENT) return FALSE;
    /* The handler runs on another thread. Never dereference a table or
       signal an event whose owner may already have released it. */
    InterlockedExchange(&uni_serve_asked, 1);
    return TRUE;
}

static void uni_serve_stop(void) {
    if (uni_listen_door != INVALID_SOCKET) uni_listen_shut(uni_listen_door);
    uni_listen_door = INVALID_SOCKET;
}

static void uni_serve_release(void) {
    uni_serve_stop();
    uni_listen_cleanup();
    if (uni_serve_handler) SetConsoleCtrlHandler(uni_serve_handler, FALSE);
    CloseHandle(uni_serve_event);
    uni_serve_event = NULL;
    uni_serve_stage = 3;
}

static int uni_serve_stopping(void) {
    return InterlockedCompareExchange(&uni_serve_asked, 0, 0) ||
           WaitForSingleObject(uni_serve_event, 0) != WAIT_TIMEOUT;
}

static uni_u64 uni_serve_words(void) {
    return uni_serve_head + uni_serve_places * uni_serve_line + 2 * uni_serve_list;
}

static uni_u64 uni_serve_marked(const uni_u64 *table) {
    return (uni_u64)(uintptr_t)table ^ 0x6372616e6b2d7376ULL;
}

static int uni_serve_table(const uni_u64 *table, uni_u64 len) {
    return uni_serve_stage == 2 && len == uni_serve_words() && table[uni_serve_mark] == uni_serve_marked(table);
}

static uni_u64 uni_serve_offset(unsigned place) {
    return uni_serve_head + place * uni_serve_line;
}

static int uni_serve_open(uni_u64 *table, uni_u64 len) {
    if (uni_serve_stage != 1 || len != uni_serve_words()) return -1;
    memset(table, 0, (size_t)len * sizeof *table);
    for (unsigned place = 0; place < uni_serve_places; ++place) {
        uni_u64 *line = table + uni_serve_offset(place);
        line[uni_serve_name] = place;
        /* One past the table ends the free list. */
        line[uni_serve_socket] = place + 1;
    }
    table[uni_serve_mark] = uni_serve_marked(table);
    if (SetConsoleCtrlHandler(uni_serve_console, TRUE)) uni_serve_handler = uni_serve_console;
    uni_serve_stage = 2;
    return 0;
}

static int uni_serve_live_name(const uni_u64 *table, uni_u64 name) {
    unsigned place = (unsigned)(name & 65535);
    if (place >= uni_serve_places) return 0;
    const uni_u64 *line = table + uni_serve_offset(place);
    return (line[uni_serve_flags] & uni_serve_live) && line[uni_serve_name] == name;
}

static int uni_serve_room(const uni_u64 *table, const unsigned char *address) {
    if (uni_serve_each == uni_serve_places) return 1;
    unsigned held = 0;
    for (unsigned i = 0; i < uni_serve_places; ++i) {
        const uni_u64 *line = table + uni_serve_offset(i);
        if ((line[uni_serve_flags] & uni_serve_live) &&
            !memcmp(line + uni_serve_peer, address, uni_listen_width == 4 ? 4 : 8) &&
            ++held == uni_serve_each) return 0;
    }
    return 1;
}

static uni_i64 uni_serve_accept(uni_u64 *table) {
    if (uni_serve_stopping()) return -4;
    unsigned place = (unsigned)table[uni_serve_free];
    if (place >= uni_serve_places || GetTickCount64() < table[uni_serve_again]) return -3;
    for (unsigned tries = 0; tries < 16; ++tries) {
        struct sockaddr_storage peer;
        int size = sizeof peer;
        SOCKET socket = accept(uni_listen_door, (struct sockaddr *)&peer, &size);
        if (socket == INVALID_SOCKET) {
            int cause = WSAGetLastError();
            if (cause == WSAEWOULDBLOCK) return -2;
            if (uni_listen_lost(cause) || cause == WSAECONNABORTED) continue;
            table[uni_serve_again] = GetTickCount64() + 100;
            return cause == WSAEMFILE || cause == WSAENOBUFS ? -3 : -1;
        }
        if (uni_serve_stopping()) { uni_listen_shut(socket); return -4; }
        if (uni_listen_private(socket)) { uni_listen_shut(socket); return -1; }
        const unsigned char *address = uni_listen_address(&peer);
        if (!uni_listen_allowed(&peer) || !uni_serve_room(table, address)) {
            uni_listen_shut(socket);
            ++uni_listen_refused;
            continue;
        }
        uni_u64 *line = table + uni_serve_offset(place);
        table[uni_serve_free] = line[uni_serve_socket];
        line[uni_serve_socket] = socket;
        line[uni_serve_flags] = uni_serve_live;
        memset(line + uni_serve_peer, 0, 16);
        memcpy(line + uni_serve_peer, address, uni_listen_width);
        return (uni_i64)line[uni_serve_name];
    }
    return -2;
}

/* One entry per socket, so simultaneous read and write readiness always
   occupies one result. Rotate the first place after filling a short list. */
static uni_i64 uni_serve_wait(uni_u64 *table, uni_u64 room, uni_i64 timeout) {
    WSAPOLLFD poll[uni_serve_most + 1];
    unsigned slots[uni_serve_most + 1];
    uni_u64 *list = table + uni_serve_words() - 2 * uni_serve_list;
    if (room > uni_serve_list) room = uni_serve_list;
    uni_u64 end = GetTickCount64() + (room && timeout > 0 ? (uni_u64)timeout : 0);
    for (;;) {
        uni_u64 now = GetTickCount64();
        int delay = end <= now ? 0 : end - now > uni_serve_slice ? uni_serve_slice : (int)(end - now);
        unsigned used = 0;
        int stopped = table[uni_serve_stopped] != 0;
        if (!stopped && uni_serve_stopping()) {
            uni_serve_stop();
            table[uni_serve_stopped] = 1;
            stopped = 1;
            delay = 0;
        }
        if (!stopped && table[uni_serve_free] < uni_serve_places) {
            if (now >= table[uni_serve_again]) {
                poll[used].fd = uni_listen_door;
                poll[used].events = UNI_LISTEN_IN;
                slots[used++] = uni_serve_places;
            } else if (table[uni_serve_again] - now < (uni_u64)delay) {
                delay = (int)(table[uni_serve_again] - now);
            }
        }
        for (unsigned i = 0; room && i < uni_serve_places; ++i) {
            unsigned place = ((unsigned)table[uni_serve_cursor] + i) % uni_serve_places;
            const uni_u64 *line = table + uni_serve_offset(place);
            unsigned flags = (unsigned)line[uni_serve_flags];
            if (!(flags & (uni_serve_reads | uni_serve_writes))) continue;
            poll[used].fd = (SOCKET)line[uni_serve_socket];
            poll[used].events = (short)(((flags & uni_serve_reads) ? UNI_LISTEN_IN : 0) |
                                        ((flags & uni_serve_writes) ? UNI_LISTEN_OUT : 0));
            slots[used++] = place;
        }
        /* WSAPoll needs at least one valid socket. A full table with
           deadlines alone can sleep on the stop event until it fires. */
        int found = 0;
        if (used) {
            found = WSAPoll(poll, used, delay);
            if (found == SOCKET_ERROR) return -1;
        } else if (stopped) Sleep((DWORD)delay);
        else if (WaitForSingleObject(uni_serve_event, (DWORD)delay) == WAIT_FAILED) return -1;
        if (!stopped && uni_serve_stopping()) {
            uni_serve_stop();
            table[uni_serve_stopped] = 1;
            stopped = 1;
            delay = 0;
        }
        if (!found && delay && GetTickCount64() < end) continue;
        unsigned incoming = 0, count = 0;
        for (unsigned at = 0; found && at < used; ++at) {
            short events = poll[at].revents;
            if (!events) continue;
            if (slots[at] == uni_serve_places) {
                if (!stopped && (events & (POLLERR | POLLHUP | POLLNVAL))) return -1;
                incoming = !stopped && (events & UNI_LISTEN_IN);
                continue;
            }
            const uni_u64 *line = table + uni_serve_offset(slots[at]);
            unsigned ready = 0;
            if (events & (POLLERR | POLLHUP | POLLNVAL)) ready = uni_serve_reads | uni_serve_writes;
            if (events & UNI_LISTEN_IN) ready |= uni_serve_reads;
            if (events & UNI_LISTEN_OUT) ready |= uni_serve_writes;
            ready &= (unsigned)line[uni_serve_flags];
            if (!ready) continue;
            list[2 * count] = line[uni_serve_name];
            list[2 * count++ + 1] = ready;
            table[uni_serve_cursor] = (slots[at] + 1) % uni_serve_places;
            if (count == room) break;
        }
        return (uni_i64)count | (uni_i64)incoming << 32 | (uni_i64)stopped << 33;
    }
}

/* Same operation numbers and results as c_server_runtime.h. Without
   an explicit v3 grant Windows continues to report NoBackend. */
static __attribute__((unused)) uni_i64 uni_net_serve(int operation, uni_u64 *table, uni_u64 len, uni_u64 name, uni_i64 value) {
    if (operation == 0) return !uni_serve_stage ? -5 : uni_serve_stage == 1 ? (uni_i64)uni_serve_places : -1;
    if (operation == 1) return (uni_i64)uni_serve_words();
    if (operation == 2) return uni_serve_open(table, len);
    if (operation == 3) {
        if (uni_serve_stage != 1) return -1;
        uni_serve_release();
        return 0;
    }
    if (!uni_serve_table(table, len)) return -1;
    if (operation == 4) return uni_serve_wait(table, name, value);
    if (operation == 5) return uni_serve_accept(table);
    if (operation == 6) {
        for (unsigned place = 0; place < uni_serve_places; ++place) {
            uni_u64 *line = table + uni_serve_offset(place);
            if (line[uni_serve_flags] & uni_serve_live) uni_listen_shut((SOCKET)line[uni_serve_socket]);
        }
        table[uni_serve_mark] = 0;
        uni_serve_release();
        return 0;
    }
    if (!uni_serve_live_name(table, name)) return -3;
    unsigned place = (unsigned)(name & 65535);
    uni_u64 *line = table + uni_serve_offset(place);
    if ((operation == 10 || operation == 11) && (value == 0 || value == 1))
        return uni_serve_option((SOCKET)line[uni_serve_socket], operation == 10, (int)value);
    if (operation == 7) return shutdown((SOCKET)line[uni_serve_socket], SD_SEND) ? -1 : 0;
    if (operation == 8) {
        uni_listen_shut((SOCKET)line[uni_serve_socket]);
        table[uni_serve_again] = 0;
        line[uni_serve_flags] = 0;
        if (name < (1ULL << 63) - 65536) {
            line[uni_serve_name] += 65536;
            line[uni_serve_socket] = table[uni_serve_free];
            table[uni_serve_free] = place;
        }
        return 0;
    }
    if (operation == 9) {
        line[uni_serve_flags] = uni_serve_live | ((unsigned)value & (uni_serve_reads | uni_serve_writes));
        return 0;
    }
    return -1;
}

static int uni_serve_transfer(int result) {
    if (result != SOCKET_ERROR) return result;
    return WSAGetLastError() == WSAEWOULDBLOCK ? -2 : -1;
}

static __attribute__((unused)) int uni_net_serve_read(int operation, const uni_u64 *table, uni_u64 words, uni_u64 name,
                                                      unsigned char *into, uni_u64 len) {
    if (!uni_serve_table(table, words)) return -1;
    if (!uni_serve_live_name(table, name)) return -3;
    const uni_u64 *line = table + uni_serve_offset((unsigned)(name & 65535));
    if (!operation) return uni_serve_transfer(recv((SOCKET)line[uni_serve_socket], (char *)into,
                                                    len > 65536 ? 65536 : (int)len, 0));
    if (operation == 2 || operation == 3)
        return uni_serve_option((SOCKET)line[uni_serve_socket], operation == 2, -1);
    if (operation != 1 || len < 16) return -1;
    memcpy(into, line + uni_serve_peer, 16);
    return (int)uni_listen_width;
}

static __attribute__((unused)) int uni_net_serve_write(const uni_u64 *table, uni_u64 words, uni_u64 name,
                                                       const unsigned char *from, uni_u64 len) {
    if (!uni_serve_table(table, words)) return -1;
    if (!uni_serve_live_name(table, name)) return -3;
    const uni_u64 *line = table + uni_serve_offset((unsigned)(name & 65535));
    return uni_serve_transfer(send((SOCKET)line[uni_serve_socket], (const char *)from, len > 65536 ? 65536 : (int)len, 0));
}
#endif
