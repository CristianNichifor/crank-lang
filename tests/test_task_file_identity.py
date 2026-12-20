"""The private native file-task guard observes only the held descriptors."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]

POSIX_FIXTURE = r'''
#define UNI_TASK_FILE_LIMIT 8
#include "c_task_file_identity.h"
#include <assert.h>
#include <fcntl.h>
#include <unistd.h>

int main(void) {
    int a=open("left", O_RDONLY), b=open("right", O_RDONLY);
    int reopened=open("left", O_RDONLY), copied=dup(a);
    int hardlink=open("alias", O_RDONLY), folder=open(".", O_RDONLY);
    int ends[2];
    assert(a>=0 && b>=0 && reopened>=0 && copied>=0 && hardlink>=0 && folder>=0);
    assert(pipe(ends)==0);

    assert(lseek(a, 1, SEEK_SET)==1 && lseek(b, 2, SEEK_SET)==2);
    errno=EDOM;
    assert(uni_task_files_independent(a,b) && errno==EDOM);
    assert(uni_task_files_independent(b,a));
    assert(lseek(a, 0, SEEK_CUR)==1 && lseek(b, 0, SEEK_CUR)==2);
    assert(!uni_task_files_independent(a,a));
    assert(!uni_task_files_independent(a,reopened));
    assert(!uni_task_files_independent(a,copied));
    assert(!uni_task_files_independent(a,hardlink));
    assert(!uni_task_files_independent(hardlink,a));
    assert(!uni_task_files_independent(a,folder));
    assert(!uni_task_files_independent(ends[0],a));
    assert(!uni_task_files_independent(a,ends[1]));
    assert(!uni_task_files_independent(a,-1));
    assert(!uni_task_files_independent(-1,b));
    int invalid=dup(a);
    assert(invalid>=0 && close(invalid)==0);
    errno=EDOM;
    assert(!uni_task_files_independent(a,invalid) && errno==EDOM);
    assert(!uni_task_files_independent(invalid,b));

    /* A replacement at the old name is unrelated to the still-held object. */
    assert(unlink("left")==0);
    int replacement=open("left", O_CREAT|O_EXCL|O_RDONLY, 0600);
    assert(replacement>=0);
    assert(uni_task_files_independent(a,replacement));
    assert(!uni_task_files_independent(a,hardlink));

    /* Guard every member, even when the first two would pass on their own.
       Replacing a path leaves its old hard link and duplicate aliased. */
    int files[4]={a,b,replacement,-1};
    errno=EDOM;
    assert(uni_task_files_distinct(files,3));
    assert(!uni_task_files_distinct(files,4));
    files[3]=copied;
    assert(!uni_task_files_distinct(files,4));
    files[3]=hardlink;
    assert(!uni_task_files_distinct(files,4));
    files[3]=ends[0];
    assert(!uni_task_files_distinct(files,4));
    assert(errno==EDOM && lseek(copied,0,SEEK_CUR)==1 && lseek(b,0,SEEK_CUR)==2);

    assert(close(a)==0 && close(b)==0 && close(reopened)==0 && close(copied)==0);
    assert(close(hardlink)==0 && close(folder)==0 && close(replacement)==0);
    assert(close(ends[0])==0 && close(ends[1])==0);
    return 0;
}
'''

METADATA_FIXTURE = r'''
#include <assert.h>
#include <errno.h>
#include <sys/stat.h>

static struct stat metadata[2];
static int failed_descriptor=-1, lookups;
static int fixture_fstat(int file, struct stat *info) {
    assert(file==0 || file==1);
    ++lookups;
    if (file==failed_descriptor) { errno=EIO; return -1; }
    *info=metadata[file];
    return 0;
}
#define fstat fixture_fstat
#include "c_task_file_identity.h"
#undef fstat

static void check(int left, int right, int result, int expected_lookups) {
    lookups=0;
    errno=EDOM;
    assert(uni_task_files_independent(left,right)==result);
    assert(lookups==expected_lookups && errno==EDOM);
}

int main(void) {
    metadata[0].st_mode=metadata[1].st_mode=S_IFREG;
    metadata[0].st_dev=metadata[1].st_dev=1;
    metadata[0].st_ino=metadata[1].st_ino=7;
    check(0,0,0,0);
    check(-1,1,0,0);
    check(0,-1,0,0);
    check(0,1,0,2);
    /* Inode numbers only identify objects within one device. */
    metadata[1].st_dev=2;
    check(0,1,1,2);
    metadata[1].st_dev=1;
    metadata[1].st_ino=8;
    check(0,1,1,2);

    /* Unknown identities cannot authorize worker dispatch. */
    metadata[1].st_ino=0;
    check(0,1,0,2);
    check(1,0,0,1);
    metadata[1].st_ino=8;
    metadata[1].st_mode=S_IFIFO;
    check(0,1,0,2);
    check(1,0,0,1);
    metadata[1].st_mode=S_IFREG;
    failed_descriptor=1;
    check(0,1,0,2);
    check(1,0,0,1);
    return 0;
}
'''

FALLBACK_FIXTURE = r'''
#define _CRT_SECURE_NO_WARNINGS 1
#include <assert.h>
#include <fcntl.h>
#ifdef _WIN32
#include <io.h>
#define fixture_open _open
#define fixture_close _close
#define FIXTURE_READ _O_RDONLY
#else
#include <unistd.h>
#define fixture_open open
#define fixture_close close
#define FIXTURE_READ O_RDONLY
#endif
TARGET_DEFINES
#include "c_task_file_identity.h"
int main(void) {
    int a=fixture_open("left", FIXTURE_READ), b=fixture_open("right", FIXTURE_READ);
    assert(a>=0 && b>=0);
    assert(!uni_task_files_independent(a,b));
    assert(!uni_task_files_independent(a,a));
    assert(!uni_task_files_independent(-1,b));
    assert(fixture_close(a)==0 && fixture_close(b)==0);
    return 0;
}
'''


class TaskFileIdentityTests(unittest.TestCase):
    def run_c(self, folder, text, *flags):
        compiler = shutil.which('clang') or shutil.which('cc')
        if not compiler:
            self.skipTest('native C compiler unavailable')
        source, binary = folder / 'guard.c', folder / 'guard.exe'
        source.write_text(text, encoding='utf-8')
        result = subprocess.run([compiler, '-std=c11', '-Wall', '-Wextra', '-Werror',
                                 '-I', str(ROOT / 'runtime/c'), *flags, str(source), '-o', str(binary)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        run = subprocess.run([str(binary)], cwd=folder, capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_identity_is_of_held_regular_files(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / 'left').write_bytes(b'left')
            (folder / 'right').write_bytes(b'right')
            if sys.platform in ('linux', 'darwin'):
                (folder / 'alias').hardlink_to(folder / 'left')
                self.run_c(folder, POSIX_FIXTURE, '-D_POSIX_C_SOURCE=200809L')
                self.run_c(folder, METADATA_FIXTURE, '-D_XOPEN_SOURCE=700')
            else:
                self.run_c(folder, FALLBACK_FIXTURE.replace('TARGET_DEFINES', ''))

    def test_unsupported_targets_return_false(self):
        targets = ('#define __wasm__ 1', '#define _WIN32 1', '#undef __linux__\n#undef __APPLE__')
        for defines in targets if sys.platform in ('linux', 'darwin') else ('',):
            with self.subTest(defines=defines), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                # The target guard must reject even valid and independent files.
                (folder / 'left').write_bytes(b'left')
                (folder / 'right').write_bytes(b'right')
                self.run_c(folder, FALLBACK_FIXTURE.replace('TARGET_DEFINES', defines))

    def test_guard_is_not_emitted_before_a_scheduler_consumes_it(self):
        scalar = 'fn main() -> i32 { return 0 }'
        files = '''import "core:host" as core_host
import "core:fs"
error Error { include fs.Error, include task.Error }
fn main(host: Host) -> Error!void {
    mut file = try fs.open_path(host.anywhere, view("file"))
    defer fs.discard(move file)
    mut room = [2]u8 { 0, 0 }
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {
        let a = try spawn tasks, fs.read(mut file, mut room)
    }
}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'program.crk'
            for text in (scalar, files):
                path.write_text(text, encoding='utf-8')
                backend = CBackend(checked(path))
                source, _ = backend.generate()
                self.assertNotIn('uni_task_files_independent', source)
                self.assertNotIn('uni_task_file_pair', source)
                self.assertNotIn('c_task_file_identity.h', backend.runtime_headers)
                self.assertEqual('c_files_runtime.h' in backend.runtime_headers, text == files)
