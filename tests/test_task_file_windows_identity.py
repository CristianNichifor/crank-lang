"""Windows read guard. An SDK model exercises refusal on other hosts."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, _guarded_file_facts
from crank_lang.backends.c.native_build import COFF
from tools.checks.conformance import checked


def windows_emitter(ir):
    emitter = CBackend(ir)
    emitter.windows_files = emitter.task_file_pair_experiment = True
    return emitter


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/task-file-read-group.crk'

# Query the real guard and dispatch seam with deterministic Win32 replies.
# Distinguish files in the *last* byte of the 128-bit ID and high volume bits.
MODEL = r'''
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#define UNI_THREADS 2
#define UNI_TASK_FILE_LIMIT 8
typedef unsigned char uni_u8;
typedef unsigned uni_task;
typedef uint32_t DWORD;
typedef void *HANDLE;
typedef struct { int Directory, DeletePending; } FILE_STANDARD_INFO;
typedef struct { DWORD FileAttributes; } FILE_BASIC_INFO;
typedef struct {
    uint64_t VolumeSerialNumber;
    struct { unsigned char Identifier[16]; } FileId;
} FILE_ID_INFO;
enum { FileStandardInfo, FileBasicInfo, FileIdInfo, FILE_TYPE_DISK,
       FILE_ATTRIBUTE_DEVICE=4, FILE_ATTRIBUTE_DIRECTORY=16, FILE_ATTRIBUTE_REPARSE_POINT=1024 };
static int selected, lookups, failed=-1, pipe_fd, invalid, calls;
static DWORD last;
static DWORD GetLastError(void) { return last; }
static void SetLastError(DWORD error) { last=error; }
/* Model MSVC even when the file runtime itself is absent, as in TCP-only groups. */
#define _MSC_VER 1930
typedef void (*_invalid_parameter_handler)(const wchar_t *,const wchar_t *,const wchar_t *,unsigned,uintptr_t);
static _invalid_parameter_handler handler;
static _invalid_parameter_handler _set_thread_local_invalid_parameter_handler(_invalid_parameter_handler next) {
    _invalid_parameter_handler previous=handler;
    handler=next;
    return previous;
}
static intptr_t _get_osfhandle(int fd) {
    assert(handler);
    if (fd==invalid) handler(NULL,NULL,NULL,0,0);
    ++lookups; errno=EMFILE; last=42;
    return fd==invalid ? -1 : fd;
}
static DWORD GetFileType(HANDLE file) { return (intptr_t)file==pipe_fd ? 0 : FILE_TYPE_DISK; }
static FILE_STANDARD_INFO info;
static FILE_BASIC_INFO basic;
static FILE_ID_INFO ids[9];
static int GetFileInformationByHandleEx(HANDLE file, int kind, void *out, DWORD bytes) {
    int fd=(int)(intptr_t)file;
    if (fd==8 && failed==kind) return 0;
    if (kind==FileStandardInfo) { assert(bytes==sizeof info); memcpy(out,&info,bytes); }
    else if (kind==FileBasicInfo) { assert(bytes==sizeof basic); memcpy(out,&basic,bytes); }
    else { assert(kind==FileIdInfo && bytes==sizeof ids[fd]); memcpy(out,&ids[fd],bytes); }
    return 1;
}
static void uni_task_group(uni_task **tasks, unsigned count, uni_u8 executor) {
    assert(count==8 && tasks && calls++==0);
    for (unsigned i=0; i<count; ++i) assert(*tasks[i]==i);
    selected=executor;
}
#include "c_task_file_windows.h"
#include "c_task_file_group.h"
static int files[8]={1,2,3,4,5,6,7,8};
static void check(int enabled, int expected, int total) {
    uni_task frames[8], *tasks[8];
    for (unsigned i=0; i<8; ++i) { frames[i]=i; tasks[i]=&frames[i]; }
    calls=lookups=0; errno=EDOM; last=71;
    uni_task_file_group(tasks,files,8,enabled);
    assert(!handler && calls==1 && selected==expected && lookups==total && errno==EDOM && last==71);
}
int main(void) {
    for (int i=1; i<=8; ++i) { ids[i].VolumeSerialNumber=1; ids[i].FileId.Identifier[15]=i; }
    assert(!uni_task_files_distinct(files,0) && !uni_task_files_distinct(files,9));
    assert(!lookups && uni_task_files_distinct(files,1) && lookups==1);
    pipe_fd=1; assert(!uni_task_files_distinct(files,1)); pipe_fd=0;
    assert(uni_task_files_independent(1,8));
    check(1,1,8); check(0,0,0);
    files[7]=1; check(1,0,0);
    files[7]=-1; check(1,0,0);
    files[7]=8; invalid=8; check(1,0,8); invalid=0;
    pipe_fd=4; check(1,0,4); pipe_fd=0;
    for (failed=0; failed<=FileIdInfo; ++failed) check(1,0,8);
    info.Directory=1; check(1,0,1); info.Directory=0;
    info.DeletePending=1; check(1,0,1); info.DeletePending=0;
    basic.FileAttributes=FILE_ATTRIBUTE_DEVICE; check(1,0,1);
    basic.FileAttributes=FILE_ATTRIBUTE_REPARSE_POINT; check(1,0,1);
    basic.FileAttributes=FILE_ATTRIBUTE_DIRECTORY; check(1,0,1); basic.FileAttributes=0;
    ids[8].VolumeSerialNumber=0; check(1,0,8);
    ids[8].VolumeSerialNumber=1; ids[8].FileId.Identifier[15]=0; check(1,0,8);
    ids[8]=ids[1]; check(1,0,8);
    ids[8].VolumeSerialNumber+=UINT64_C(1)<<32; check(1,1,8);
    return 0;
}
'''

HOST = r'''
#undef NDEBUG
#include <assert.h>
int main(int argc, char **argv) {
    assert(argc==2);
    int left=uni_sys_open(L"left", UNI_OPEN_READ), right=uni_sys_open(L"right", UNI_OPEN_READ);
    assert(left>=0 && right>=0);
    int ends[2], copy=_dup(left);
    assert(copy>=0 && !_pipe(ends,4096,_O_BINARY));
    assert(_lseeki64(left,1,SEEK_SET)==1 && _lseeki64(right,2,SEEK_SET)==2);
    errno=EDOM; SetLastError(71);
    assert(uni_task_files_independent(left,right));
    assert(GetLastError()==71 && errno==EDOM);
    assert(!uni_task_files_independent(left,copy));
    assert(!uni_task_files_independent(left,ends[0]));
    assert(_lseeki64(copy,0,SEEK_CUR)==1 && _lseeki64(right,0,SEEK_CUR)==2);
    assert(!_close(copy) && !_close(left) && !_close(right));
    assert(!_close(ends[0]) && !_close(ends[1]));
    /* Replace the path while retaining the original identity through two handles. */
    assert(CopyFileW(L"left",L"replace",TRUE));
    HANDLE initial=CreateFileW(L"replace", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE,
                               NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    assert(initial!=INVALID_HANDLE_VALUE);
    int held=_open_osfhandle((intptr_t)initial, _O_BINARY | _O_RDONLY);
    assert(held>=0 && MoveFileW(L"replace",L"moved"));
    assert(CopyFileW(L"left",L"replace",TRUE));
    int same=uni_sys_open(L"moved", UNI_OPEN_READ), fresh=uni_sys_open(L"replace", UNI_OPEN_READ);
    assert(same>=0 && fresh>=0);
    assert(!uni_task_files_independent(held,same) && uni_task_files_independent(held,fresh));
    assert(!_close(same) && !_close(fresh) && !_close(held));
    assert(DeleteFileW(L"replace") && DeleteFileW(L"moved"));
    mode=argv[1][0];
    caller=GetCurrentThreadId();
    queries=0;
    int result=uni_generated_main();
    assert(queries==(mode=='d' ? 0 : 4));
    assert(mode=='1' ? started==3 : ordered==4);
    assert(dispatches==1 && admitted==(argv[1][0]=='1'));
    return result;
}
'''


TRACE = r'''
#undef NDEBUG
#include <assert.h>
static DWORD caller;
static const int *held_files;
static unsigned ordered;
static int started;
static void trace_task(int file) {
    unsigned i=0;
    while (i<4 && held_files[i]!=file) ++i;
    assert(i<4);
    if (mode!='1') {
        assert(GetCurrentThreadId()==caller && ordered++==i);
    } else if (i==0) {
        /* Hold the caller until the worker enters all three queued thunks. */
        assert(GetCurrentThreadId()==caller);
        while (__atomic_load_n(&started,__ATOMIC_ACQUIRE)!=3) UNI_POOL_YIELD();
    } else {
        assert(GetCurrentThreadId()!=caller);
        __atomic_fetch_add(&started,1,__ATOMIC_RELEASE);
    }
}
'''


def source(folder):
    program = folder / 'read.crk'
    program.write_text(FIXTURE.read_text().replace('fs.read_at(mut right, mut b, offset)',
                                                  'fs.read(mut right, mut b)'))
    generated = windows_emitter(checked(program)).generate()[0]
    call = 'uni_task_group(tasks,count,executor);'
    assert generated.count(call) == 1
    site, = (line for line in generated.splitlines() if line.strip().startswith('uni_task_file_group('))
    for marker, before, after in (
        ('static inline int uni_task_win_disk_id(int file, FILE_ID_INFO *identity) {', TRACE, ' ++queries;'),
        (call, 'held_files=files; ++dispatches; admitted=executor; ', ' held_files=NULL;'),
        ('f->result = u_function_core_fs_read_', 'trace_task(f->a0->f_handle); ', ''),
        (site, "if (mode=='d') arg_last->f_rights=0; ", " if (mode=='d') arg_last->f_rights=1;"),
        ('int got=uni_file_input(file,', "if (mode=='d' && !failed_once++) return -1; ", ''),
    ):
        assert generated.count(marker) == (4 if marker.startswith('f->result') else 1)
        generated = generated.replace(marker, before + marker + after)
    return ('#define main uni_generated_main\nstatic int admitted, dispatches, queries, failed_once;\n'
            'static char mode;\n' + generated + '\n#undef main\n' + HOST)


class WindowsReadGuardTests(unittest.TestCase):
    def test_group_with_positioned_read(self):
        ir = checked(FIXTURE)
        windows = windows_emitter(ir)
        generated = windows.generate()[0]
        self.assertIn('uni_task_win_disk_id', generated)
        self.assertIn('#define UNI_FILE_AT 1', generated)
        self.assertIn('ReadFile(reopened,', generated)
        self.assertNotIn('_open_osfhandle((intptr_t)reopened', generated)
        public = CBackend(ir)
        public.task_file_pair_experiment = True
        text = public.generate()[0]
        self.assertIn('uni_task_file_group(', text)
        self.assertNotIn('uni_task_win_disk_id', text)
        self.assertNotIn('c_task_file_windows.h', public.runtime_headers)

    @unittest.skipUnless(sys.platform != 'win32' and shutil.which('clang'), 'portable Win32 model needs Clang')
    def test_guard_and_whole_group_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'model.c'
            path.write_text(MODEL)
            binary = Path(temp) / 'model'
            subprocess.run(['clang', '-std=c11', '-O2', '-I', ROOT / 'runtime/c', path, '-o', binary],
                           check=True, timeout=30)
            subprocess.run([binary], check=True, timeout=10)

    @unittest.skipUnless(sys.platform == 'win32' and shutil.which('clang'), 'Windows Clang')
    def test_native_pool_and_hard_link_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            path = folder / 'module.c'
            path.write_text(source(folder))
            binary = folder / 'module.exe'
            subprocess.run(['clang', '-std=c11', '-DUNI_THREADS=2', '-O2', path, *COFF.link_options(),
                            '-o', binary],
                           check=True, timeout=60)
            for name, data in zip(('left', 'right', 'middle', 'last'), (b'ab', b'xy', b'12', b'de')):
                (folder / name).write_bytes(data)
            for mode, expected in [('1', b'97 120 49 100\n98 121 50 101\n'),
                                   ('d', b'Error.ReadFailed\n0 120 49 0\n97 121 50 100\n'),
                                   ('0', b'97 120 49 97\n98 121 50 98\n')]:
                if mode == '0':
                    (folder / 'last').unlink()
                    (folder / 'last').hardlink_to(folder / 'left')
                run = subprocess.run([binary, mode], cwd=folder, capture_output=True, timeout=20)
                self.assertEqual((run.returncode, run.stdout, run.stderr), (0, expected, b''))

    def test_pair_dispatch_and_build_facts_include_positioned_groups(self):
        facts = {'target': 'x86_64-pc-windows-msvc', 'compile': ['clang', '-DUNI_THREADS=2']}
        for unified in (True, False):
            with self.subTest(unified=unified):
                emitter = windows_emitter(checked(FIXTURE.with_name('task-file-read-parallel.crk')))
                emitter.parallel_io = unified
                text = emitter.generate()[0]
                self.assertNotIn('uni_task_file_pair(', text)
                self.assertEqual(text.count('uni_task_file_group('), 5)  # Definition plus four groups.
                self.assertIn('#define UNI_TASK_FILE_LIMIT ' + ('32' if unified else '8'), text)
                self.assertIn('c_task_file_windows.h', emitter.runtime_headers)
                self.assertNotIn('c_task_file_identity.h', emitter.runtime_headers)
                entries = _guarded_file_facts(emitter, facts)
                self.assertEqual(len(entries), 8)
                for entry in entries:
                    condition = entry['conditional']['condition']
                    self.assertIn('hosted Windows', condition)
                    self.assertIn('128-bit file ID', condition)
                    self.assertNotIn('inode', condition)
                for other in (dict(facts, target='x86_64-linux-gnu'), dict(facts, compile=['-DUNI_THREADS=1'])):
                    self.assertEqual(_guarded_file_facts(emitter, other), [])

    def test_unified_option_accepts_read_and_write_groups(self):
        for path in (FIXTURE, FIXTURE.with_name('task-file-write-group.crk'), ROOT / 'tests/support/parallel-io.crk'):
            with self.subTest(path=path):
                emitter = windows_emitter(checked(path))
                emitter.parallel_io = True
                self.assertIn('uni_task_file_group(', emitter.generate()[0])

    def test_deadline_group_uses_windows_wait_and_identity_guard(self):
        emitter = windows_emitter(checked(FIXTURE.with_name('task-file-deadline-at.crk')))
        emitter.task_file_cancel_experiment = emitter.file_read_deadlines = True
        text = emitter.generate()[0]
        self.assertIn('#define UNI_TASK_WIN_FILE_DEADLINES 1', text)
        self.assertIn('uni_task_file_group_enter(', text)
        self.assertIn('uni_task_win_disk_id', text)

    @unittest.skipUnless(sys.platform == 'win32' and shutil.which('clang'), 'Windows Clang')
    def test_native_grouped_deadline_preserves_positioned_cursors(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for name, data in zip(('left', 'middle', 'right'), (b'ab', b'xy', b'12')):
                (folder / name).write_bytes(data)
            output = folder / 'out'
            subprocess.run([sys.executable, ROOT / 'crank', 'build', FIXTURE.with_name('task-file-deadline-at.crk'),
                            '--target', 'native', '--threads', '2', '--parallel-file-reads',
                            '--file-read-deadlines', '--build-facts', '--native-artifact', 'exe', '-o', output],
                           check=True, cwd=folder, timeout=120)
            facts = json.loads((output / 'build.json').read_text())
            self.assertEqual(len(facts['guarded_deadline_reads']), 3)
            run = subprocess.run([output / COFF.program_name], cwd=folder, capture_output=True, timeout=20)
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b'97 121 50\n98 120 49\n', b''))

    @unittest.skipUnless(sys.platform == 'win32' and shutil.which('clang'), 'Windows Clang')
    def test_native_build_options_and_ordinary_rebuild(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            program = folder / 'read.crk'
            program.write_text(FIXTURE.read_text())
            for name, data in zip(('left', 'right', 'middle', 'last'), (b'ab', b'xy', b'12', b'de')):
                (folder / name).write_bytes(data)
            output = folder / 'out'
            for flags, key in [(('--parallel-file-reads',), 'guarded_file_reads'),
                               (('--parallel-io',), 'guarded_io'), ((), None)]:
                with self.subTest(flags=flags):
                    subprocess.run([sys.executable, ROOT / 'crank', 'build', program, '--target', 'native',
                                    '--threads', '2', '--build-facts', '--native-artifact', 'exe',
                                    '-o', output, *flags], check=True, cwd=folder, timeout=120)
                    facts = json.loads((output / 'build.json').read_text())
                    self.assertEqual(set(facts) & {'guarded_file_reads', 'guarded_io'}, {key} if key else set())
                    if key:
                        self.assertEqual(len(facts[key]), 4)
                    run = subprocess.run([output / COFF.program_name], cwd=folder, capture_output=True, timeout=20)
                    self.assertEqual((run.returncode, run.stdout, run.stderr),
                                     (0, b'97 121 49 100\n98 120 50 101\n', b''))
