#define _DEFAULT_SOURCE 1
#define _DARWIN_C_SOURCE 1
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "c_runtime.h"
#include "c_files_runtime.h"
#include "c_dir_runtime.h"

/* Exercise failure after acquisition without relying on filesystem policy. */
static int fail_truncate, attempted=-1;
static int probe_truncate(int file, uni_u64 size) {
    assert(size==0);
    attempted=file;
    if (fail_truncate) {
        errno=EACCES;
        return -1;
    }
    return uni_file_truncate(file,size);
}
#define uni_file_truncate probe_truncate
#include "c_file_update_runtime.h"
#undef uni_file_truncate

int main(int argc, char **argv) {
    assert(argc==4 || argc==5);
    int directory=atoi(argv[1]), file=-42;
    int append=argc==5 && !strcmp(argv[4],"append");
    int empty=argc==5 && !append;
    fail_truncate=empty && !strcmp(argv[4],"deny");
    const unsigned char *path=(const unsigned char *)argv[3];
    int status=(append ? uni_open_locked_append : empty ? uni_open_locked_empty : uni_open_locked_update)(
        directory,atoi(argv[2]),path,strlen(argv[3]),&file);
    assert(fcntl(directory,F_GETFD)>=0);
    if (status==UNI_LOCK_ACQUIRED) {
        char first;
        assert(file>2 && (fcntl(file,F_GETFD)&FD_CLOEXEC));
        assert(lseek(file,0,append ? SEEK_SET : SEEK_CUR)==0);
        if (append) {
            assert(attempted==-1);
            int flags=fcntl(file,F_GETFL);
            assert(flags>=0 && (flags&O_ACCMODE)==O_WRONLY && (flags&O_APPEND));
            assert(read(file,&first,1)==-1 && errno==EBADF);
        } else if (empty) {
            assert(attempted==file && uni_file_size(file)==0);
        } else {
            assert(attempted==-1);
            assert(read(file,&first,1)==1 && first=='a');
        }
        assert(write(file,"X",1)==1);
        assert(uni_file_close(file)==0);
        assert(fcntl(file,F_GETFD)<0 && errno==EBADF);
    } else {
        assert(file==-42);
        if (fail_truncate) {
            assert(attempted>2 && fcntl(attempted,F_GETFD)<0 && errno==EBADF);
        } else assert(attempted==-1);
    }
    printf("%d\n",status);
}
