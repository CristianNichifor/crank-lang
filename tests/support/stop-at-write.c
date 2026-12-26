/* Loaded before the C library (LD_PRELOAD): stops a program at one of its changes to files.
 * STOP=HOW:N names the Nth write, sync or truncate, and how it ends:
 *   before, after  the program is killed before or after it
 *   half           a write leaves its first half, and the program is killed
 *   error          it fails with EIO, and the ones after it work again
 *   broken         it and all later ones fail with EIO
 *   short          a write accepts half of the data and returns
 *   full           this write and all later ones find the disk full, after half of the data
 *   count          nothing happens; each one says so on standard error */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <unistd.h>

static char how[16];
static int wanted, number;

static ssize_t real_write(int file, const void *data, size_t size) {
    static ssize_t (*call)(int, const void *, size_t);
    if (!call) call = (ssize_t (*)(int, const void *, size_t))dlsym(RTLD_NEXT, "write");
    return call(file, data, size);
}

static int is(const char *name) { return strcmp(how, name) == 0; }

/* Whether this is the call. */
static int reached(void) {
    if (!wanted) {
        const char *stop = getenv("STOP");
        if (!stop || sscanf(stop, "%15[a-z]:%d", how, &wanted) != 2) abort();
    }
    number++;
    if (is("count")) real_write(2, "call\n", 5);
    return is("full") || is("broken") ? number >= wanted : number == wanted;
}

static void stop(void) {
    kill(getpid(), SIGKILL);
    for (;;) pause();
}

ssize_t write(int file, const void *data, size_t size) {
    if (file <= 2 || !reached() || is("count")) return real_write(file, data, size);
    if (is("before")) stop();
    if (is("error") || is("broken")) { errno = EIO; return -1; }
    if (is("short")) return real_write(file, data, size > 1 ? size / 2 : size);
    if (is("full") && size < 4096) { errno = ENOSPC; return -1; }
    ssize_t written = real_write(file, data, is("after") ? size : size / 2);
    if (!is("full")) stop();
    return written;
}

static int other(const char *name, int file, off_t size, int sized) {
    int ends = reached() && !is("count") && !is("full");
    if (ends && (is("before") || is("half"))) stop();
    if (ends && (is("error") || is("broken"))) { errno = EIO; return -1; }
    void *call = dlsym(RTLD_NEXT, name);
    int result = sized ? ((int (*)(int, off_t))call)(file, size) : ((int (*)(int))call)(file);
    if (ends) stop();
    return result;
}

int fsync(int file) { return other("fsync", file, 0, 0); }
int fdatasync(int file) { return other("fdatasync", file, 0, 0); }
int ftruncate(int file, off_t size) { return other("ftruncate", file, size, 1); }
int ftruncate64(int file, off_t size) { return other("ftruncate64", file, size, 1); }
