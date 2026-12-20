#define _DEFAULT_SOURCE 1
#define _DARWIN_C_SOURCE 1
#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>
#include "c_runtime.h"

/* Force interruptions after open, then fail either stat or truncate.
   A late error on close must never trigger another close. */
static int failed_stat, failed_truncate, queries, trims, closes, candidate;
static int query(int fd, struct stat *info) {
    candidate=fd;
    ++queries;
    if (queries%2) { errno=EINTR; return -1; }
    if (failed_stat) { errno=EIO; return -1; }
    return fstat(fd,info);
}
static int trim(int fd, off_t length) {
    assert(fd==candidate && length==0);
    ++trims;
    if (trims%2) { errno=EINTR; return -1; }
    if (failed_truncate) { errno=EIO; return -1; }
    return ftruncate(fd,length);
}
static int walking;
static int release(int fd) {
    if (walking) { ++closes; return close(fd); }
    ++closes;
    assert(fd==candidate && close(fd)==0);
    errno=EINTR;
    return -1;
}
#define fstat query
#define ftruncate trim
#define close release
#include "c_files_runtime.h"
#include "c_dir_runtime.h"
#undef close
#undef ftruncate
#undef fstat

int main(void) {
    const uni_u8 path[]="held";
    int root=open(".",O_RDONLY|O_DIRECTORY);
    assert(root>2);
    failed_stat=1;
    assert(uni_path_open(path,4,0)==UNI_FILE_FAILED);
    assert(uni_host_dir_open(root,path,4,0)==UNI_FILE_FAILED);
    assert(uni_host_dir_create(root,path,4,0)==UNI_FILE_FAILED);
    assert(closes==3 && queries==6 && trims==0);
    failed_stat=0;
    failed_truncate=1;
    assert(uni_host_dir_create(root,path,4,0)==UNI_FILE_FAILED);
    assert(closes==4 && queries==8 && trims==2);
    int input=uni_path_open(path,4,0);
    assert(input>2 && uni_file_size(input)==3 && uni_file_kind(input)==0);
    assert(queries==14 && close(input)==0);
    failed_truncate=0;
    int output=uni_host_dir_create(root,path,4,0);
    assert(output>2 && uni_file_size(output)==0 && trims==4 && closes==4);
    assert(close(output)==0);

    /* Leave one slot for the intermediate folder but none for the file.
       The failed walk must give that slot back and leave the root alone. */
    walking=1;
    struct rlimit original;
    assert(getrlimit(RLIMIT_NOFILE,&original)==0);
    struct rlimit limited=original;
    limited.rlim_cur=(rlim_t)output+1;
    assert(setrlimit(RLIMIT_NOFILE,&limited)==0);
    assert(uni_host_dir_open(root,(const uni_u8 *)"sub/nested",10,0)==UNI_FILE_FAILED);
    assert(closes==5);
    assert(uni_host_dir_open(root,path,4,0)==output);
    assert(setrlimit(RLIMIT_NOFILE,&original)==0);
    assert(close(output)==0 && close(root)==0);
}
