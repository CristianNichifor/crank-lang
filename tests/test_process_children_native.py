"""The C of process.Children: under the sanitizers, from two threads and with closed standard streams."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests import test_process_children as children

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r"""
#define _GNU_SOURCE 1
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>
typedef uint8_t uni_u8;
typedef uint64_t uni_u64;
typedef int32_t uni_i32;
static int uni_file_above(int handle) {
    if (handle>=0 && handle<=2) { int moved=fcntl(handle,F_DUPFD_CLOEXEC,3); close(handle); return moved; }
    return handle;
}
#include "c_process_runtime.h"
#include "c_process_children.h"

static int word(const uni_u8 *at) { return (int)(at[0] | at[1]<<8 | at[2]<<16 | (unsigned)at[3]<<24); }

static void set_limit(uni_u8 *slot, uni_u64 limit) {
    memset(slot,0,72);
    for (int i=0; i<8; ++i) slot[64+i]=(uni_u8)(limit>>(8*i));
}

/* What a child finds open above its standard streams. */
static const uni_u8 look[]="sh\0-c\0for n in 3 4 5 6 7 8 9; do if { true >&$n; } 2>/dev/null; then echo $n; fi; done";

static void *launches(void *limit) {
    for (int round=0; round<40; ++round) {
        uni_u8 slots[4*72];
        for (int i=0; i<4; ++i) {
            set_limit(slots+72*i,*(uni_u64 *)limit);
            assert(uni_process_start(look,sizeof look,slots+72*i,72)==0);
        }
        for (int left=4; left; --left) {
            int at=uni_process_wait_any(slots,(uni_u64)left*72);
            assert(at>=0 && at<left && word(slots+72*at+40)==0);
            for (int i=0; i<2; ++i) {
                char byte;
                int file=word(slots+72*at+4*i);
                assert(file>2 && (fcntl(file,F_GETFD)&FD_CLOEXEC));
                assert(read(file,&byte,1)==0 && close(file)==0);
            }
            memmove(slots+72*at,slots+72*(at+1),(size_t)(left-at-1)*72);
        }
    }
    return NULL;
}

int main(void) {
    int before=dup(1);
    close(before);
    uni_u64 limits[2]={100,(uni_u64)-1};
    pthread_t threads[2];
    for (int i=0; i<2; ++i) assert(!pthread_create(threads+i,NULL,launches,limits+i));
    for (int i=0; i<2; ++i) assert(!pthread_join(threads[i],NULL));

    uni_u8 slots[2*72];
    /* Without a folder for the captures nothing starts. */
    assert(!setenv("TMPDIR","/no/such/folder",1));
    const uni_u8 marker[]="touch\0marker";
    for (int i=0; i<2; ++i) {
        set_limit(slots,limits[i]);
        assert(uni_process_start(marker,sizeof marker,slots,72)==-1);
    }
    assert(access("marker",F_OK)==-1 && !setenv("TMPDIR",".",1));

    /* A capture that fails ends its own child and leaves the other alone. */
#ifdef __linux__
    struct rlimit original;
    assert(getrlimit(RLIMIT_FSIZE,&original)==0);
    struct rlimit small={8,original.rlim_max};
    const uni_u8 noisy[]="sh\0-c\0echo 123456789; exec sleep 30", calm[]="sh\0-c\0sleep 0.3; echo 12";
    for (int i=0; i<2; ++i) set_limit(slots+72*i,100);
    assert(uni_process_start(calm,sizeof calm,slots,72)==0);
    assert(uni_process_start(noisy,sizeof noisy,slots+72,72)==0);
    assert(setrlimit(RLIMIT_FSIZE,&small)==0);
    assert(uni_process_wait_any(slots,2*72)==1 && word(slots+72+40)==-1);
    assert(uni_process_wait_any(slots,72)==0 && word(slots+40)==0);
    assert(close(word(slots))==0 && close(word(slots+4))==0);
    assert(setrlimit(RLIMIT_FSIZE,&original)==0);
#endif

    /* Stopping reaps what still runs and what has ended. */
    const uni_u8 slow[]="sleep\0" "30", fast[]="true";
    for (int i=0; i<2; ++i) set_limit(slots+72*i,limits[i]);
    assert(uni_process_start(slow,sizeof slow,slots,72)==0);
    assert(uni_process_start(fast,sizeof fast,slots+72,72)==0);
    assert(uni_process_stop(slots,2*72)==0);
    assert(waitpid(-1,NULL,WNOHANG)==-1 && errno==ECHILD);

    /* An embedder that ignores SIGCHLD: the status is lost, and nothing waits for ever. */
    assert(signal(SIGCHLD,SIG_IGN)!=SIG_ERR);
    set_limit(slots,100);
    assert(uni_process_start(fast,sizeof fast,slots,72)==0);
    assert(uni_process_wait_any(slots,72)==0 && word(slots+40)==-1);
    assert(signal(SIGCHLD,SIG_DFL)!=SIG_ERR);

    int after=dup(1);
    assert(after==before && close(after)==0);

    /* With closed standard streams the two captures stay apart. */
    assert(close(0)==0 && close(1)==0);
    const uni_u8 emit[]="sh\0-c\0cat; printf out; printf err >&2";
    for (int k=0; k<2; ++k) {
        set_limit(slots,limits[k]);
        assert(uni_process_start(emit,sizeof emit,slots,72)==0 && uni_process_wait_any(slots,72)==0);
        for (int i=0; i<2; ++i) {
            char text[8];
            int file=word(slots+4*i);
            assert(file>2 && read(file,text,sizeof text)==3 && !memcmp(text,i ? "err" : "out",3) && close(file)==0);
            assert(fcntl(i,F_GETFD)==-1);
        }
    }
    return 0;
}
"""


@unittest.skipIf(os.name == "nt", "POSIX runtime")
class RuntimeTests(unittest.TestCase):
    def test_two_threads_failures_and_closed_streams(self):
        with tempfile.TemporaryDirectory() as folder:
            source, binary = Path(folder) / "children.c", Path(folder) / "children"
            source.write_text(HARNESS)
            subprocess.run(["clang", "-std=c11", "-Wall", "-Werror", "-Wno-unused-function", "-pthread", "-I", ROOT / "runtime/c",
                            source, "-o", binary], check=True, timeout=60)
            done = subprocess.run([binary], cwd=folder, env={**os.environ, "TMPDIR": folder}, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)


@unittest.skipUnless(sys.platform == "linux", "the leak sanitizer")
class SanitizedTests(children.Programs, unittest.TestCase):
    @classmethod
    def prepare(cls):
        out = cls.home / "c"
        subprocess.run([sys.executable, str(ROOT / "crank.py"), "build", str(cls.source), "--emit", "c", "-o", str(out)],
                       check=True, capture_output=True, timeout=300)
        subprocess.run([shutil.which("clang"), "-std=c11", "-O1", "-g", "-w", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        str(out / "module.c"), "-lm", "-pthread", "-o", str(out / "program")], check=True, capture_output=True, timeout=300)
        return [str(out / "program")]


if __name__ == "__main__": unittest.main()
