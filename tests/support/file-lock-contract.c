/* Compare the private advisory lock contract with Windows byte-range locks. */
#define _DEFAULT_SOURCE 1
#define _CRT_SECURE_NO_WARNINGS 1
#include <assert.h>
#include <stdio.h>
#ifdef _WIN32
#include <io.h>
#include <windows.h>
#define fileno _fileno
#endif
#include "c_file_locks_runtime.h"

int main(void) {
    FILE *owner=fopen("file.bin","r+b"), *other=fopen("file.bin","r+b");
    assert(owner && other);
    int held=fileno(owner), separate=fileno(other);
#ifdef _WIN32
    assert(uni_file_try_lock(held)==UNI_LOCK_UNAVAILABLE);
    HANDLE first=(HANDLE)_get_osfhandle(held), second=(HANDLE)_get_osfhandle(separate);
    DWORD flags=LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY;
    OVERLAPPED region={0};
    assert(LockFileEx(first,flags,0,1,0,&region));
    /* Repeating the same acquisition conflicts even on the owning handle. */
    OVERLAPPED again={0};
    assert(!LockFileEx(first,flags,0,1,0,&again));
    assert(GetLastError()==ERROR_LOCK_VIOLATION);
    /* Even a reader that did not attempt a lock is excluded. */
    char byte;
    DWORD got;
    assert(!ReadFile(second,&byte,1,&got,NULL));
    assert(GetLastError()==ERROR_LOCK_VIOLATION);
    assert(UnlockFileEx(first,0,1,0,&region));
    assert(ReadFile(second,&byte,1,&got,NULL) && got==1 && byte=='a');
#else
    assert(uni_file_try_lock(held)==UNI_LOCK_ACQUIRED);
    assert(uni_file_try_lock(held)==UNI_LOCK_ACQUIRED);
    assert(uni_file_try_lock(separate)==UNI_LOCK_BUSY);
    assert(fgetc(other)=='a');
#endif
    assert(fclose(other)==0);
    assert(fclose(owner)==0);
    return 0;
}
