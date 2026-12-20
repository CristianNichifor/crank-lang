/* Darwin exposes st_mtimespec in its extended stat layout. */
#if defined(_WIN32)
#define _CRT_SECURE_NO_WARNINGS 1
#elif defined(__APPLE__)
#define _DARWIN_C_SOURCE 1
#elif !defined(_WIN32) && !defined(__wasm__)
#define _POSIX_C_SOURCE 200809L
#endif
#include "c_file_time_runtime.h"
#ifdef __wasm__
#define WASI(name) __attribute__((import_module("wasi_snapshot_preview1"), import_name(#name)))
WASI(path_open) extern int path_open(int, int, const char *, int, int, uint64_t, uint64_t, int, int *);
WASI(fd_filestat_get) extern int fd_filestat_get(int, uint64_t *);
WASI(fd_read) extern int fd_read(int, const void *, int, uint32_t *);
WASI(fd_write) extern int fd_write(int, const void *, int, uint32_t *);
WASI(fd_close) extern int fd_close(int);
struct iovec { const void *data; uint32_t len; };
static void check_byte(int fd, char expected) {
    char byte=0;
    uint32_t count=0;
    struct iovec iov={&byte,1};
    if (fd_read(fd,&iov,1,&count) || count!=1 || byte!=expected) __builtin_trap();
}
void _start(void) {
    int fd=-1, cause=path_open(3,0,"held",4,0,(UINT64_C(1)<<21)|(UINT64_C(1)<<1),0,0,&fd);
    uint64_t data[8]={0};
    if (!cause) {
        check_byte(fd,'a');
        cause=fd_filestat_get(fd,data);
        check_byte(fd,'b');
        if (fd_close(fd)) __builtin_trap();
    }
    int64_t nanos=42;
    int status=uni_file_time_from_wasi(cause,(uint8_t)data[2],data[6],&nanos);
    if (fd>=0) {
        uint64_t closed[8]={0};
        int64_t untouched=42;
        int closed_cause=fd_filestat_get(fd,closed);
        if (!closed_cause || uni_file_time_from_wasi(closed_cause,0,0,&untouched)==0 || untouched!=42)
            __builtin_trap();
    }
    uint64_t result[4]={(uint64_t)cause,data[6],(uint64_t)(int64_t)status,(uint64_t)nanos};
    struct iovec iov={result,sizeof(result)};
    uint32_t count;
    fd_write(1,&iov,1,&count);
}
#else
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>

static void conversions(void) {
    int64_t nanos=42;
    const uint64_t epoch=UINT64_C(116444736000000000), span=INT64_MAX/100;
    assert(uni_file_time_from_ticks(epoch,&nanos)==0 && nanos==0);
    assert(uni_file_time_from_ticks(epoch-1,&nanos)==0 && nanos==-100);
    assert(uni_file_time_from_ticks(epoch+span,&nanos)==0 && nanos==INT64_MAX-7);
    assert(uni_file_time_from_ticks(epoch-span,&nanos)==0 && nanos==INT64_MIN+8);
    nanos=42;
    assert(uni_file_time_from_ticks(epoch+span+1,&nanos)==-2 && nanos==42);
    assert(uni_file_time_from_ticks(epoch-span-1,&nanos)==-2 && nanos==42);
    assert(uni_file_time_from_ticks(UINT64_MAX,&nanos)==-2 && nanos==42);
    assert(uni_file_time_from_ticks(0,&nanos)==-2 && nanos==42);
    assert(uni_file_time_from_parts(-1,999999999,&nanos)==0 && nanos==-1);
    assert(uni_file_time_from_parts(-1,876543211,&nanos)==0 && nanos==-123456789);
    assert(uni_file_time_from_parts(-9223372037LL,145224192,&nanos)==0 && nanos==INT64_MIN);
    assert(uni_file_time_from_parts(-9223372037LL,145224191,&nanos)==-2 && nanos==INT64_MIN);
    assert(uni_file_time_from_parts(9223372036LL,854775807,&nanos)==0 && nanos==INT64_MAX);
    assert(uni_file_time_from_parts(9223372036LL,854775808,&nanos)==-2 && nanos==INT64_MAX);
    assert(uni_file_time_from_parts(0,1000000000,&nanos)==-1 && nanos==INT64_MAX);
    assert(uni_file_time_from_parts(0,-1,&nanos)==-1 && nanos==INT64_MAX);
    assert(uni_file_time_from_parts(0,0,&nanos)==0 && nanos==0);
    assert(uni_file_time_from_wasi(0,4,INT64_MAX,&nanos)==0 && nanos==INT64_MAX);
    assert(uni_file_time_from_wasi(0,4,UINT64_MAX,&nanos)==-2 && nanos==INT64_MAX);
    assert(uni_file_time_from_wasi(0,0,0,&nanos)==-2 && nanos==INT64_MAX);
    assert(uni_file_time_from_wasi(0,3,0,&nanos)==-2 && nanos==INT64_MAX);
    assert(uni_file_time_from_wasi(8,4,0,&nanos)==-1 && nanos==INT64_MAX);
    assert(uni_file_time_from_wasi(76,4,0,&nanos)==-5 && nanos==INT64_MAX);
    assert(uni_file_time_from_wasi(58,4,0,&nanos)==-2 && nanos==INT64_MAX);
    assert(uni_file_time_from_wasi(61,4,0,&nanos)==-2 && nanos==INT64_MAX);
}

#if defined(_WIN32) && defined(_MSC_VER)
static void held_file(int64_t expected) {
    int rd=_open("held",_O_RDONLY|_O_BINARY), wr=_open("held",_O_WRONLY|_O_BINARY);
    int device=_open("NUL",_O_RDONLY);
    int64_t nanos=42;
    char byte;
    assert(rd>=0 && wr>=0 && device>=0);
    assert(_read(rd,&byte,1)==1 && byte=='a');
    assert(_lseek(wr,1,SEEK_SET)==1);
    assert(uni_file_modified_ns(rd,&nanos)==0 && nanos==expected);
    nanos=42;
    int status=uni_file_modified_ns(wr,&nanos);
    assert((status==0 && nanos==expected) || (status==UNI_FILE_TIME_DENIED && nanos==42));
    assert(_lseek(wr,0,SEEK_CUR)==1);
    assert(_read(rd,&byte,1)==1 && byte=='b');
    nanos=42;
    assert(uni_file_modified_ns(device,&nanos)==UNI_FILE_TIME_UNAVAILABLE && nanos==42);
    /* Replace the device slot with a duplicate, then close the original. */
    assert(_dup2(rd,device)==0 && _close(rd)==0);
    assert(uni_file_modified_ns(rd,&nanos)==UNI_FILE_TIME_FAILED && nanos==42);
    assert(uni_file_modified_ns(device,&nanos)==0 && nanos==expected);
    assert(_read(device,&byte,1)==1 && byte=='c');
    assert(_close(device)==0 && _close(wr)==0);
    nanos=42;
    assert(uni_file_modified_ns(-1,&nanos)==UNI_FILE_TIME_FAILED && nanos==42);
}
#elif !defined(_WIN32)
static void held_overflow(void) {
    int rd=open("held",O_RDONLY), wr=open("held",O_WRONLY);
    int64_t nanos=42;
    char byte;
    assert(rd>=0 && wr>=0);
    assert(read(rd,&byte,1)==1 && byte=='a');
    assert(uni_file_modified_ns(rd,&nanos)==UNI_FILE_TIME_UNAVAILABLE && nanos==42);
    assert(uni_file_modified_ns(wr,&nanos)==UNI_FILE_TIME_UNAVAILABLE && nanos==42);
    assert(read(rd,&byte,1)==1 && byte=='b');
    assert(close(rd)==0 && close(wr)==0);
}

static void held_file(int64_t expected) {
    int rd=open("held",O_RDONLY), wr=open("held",O_WRONLY), dir=open(".",O_RDONLY);
    int64_t nanos=42;
    char byte;
    assert(rd>=0 && wr>=0 && dir>=0);
    assert(read(rd,&byte,1)==1 && byte=='a');
    assert(lseek(wr,1,SEEK_SET)==1);
    assert(uni_file_modified_ns(rd,&nanos)==0 && nanos==expected);
    assert(uni_file_modified_ns(wr,&nanos)==0 && nanos==expected);
    assert(lseek(wr,0,SEEK_CUR)==1);
    assert(rename("held","old")==0);
    FILE *replacement=fopen("held","wb");
    assert(replacement);
    assert(fputs("replacement",replacement)>=0 && fclose(replacement)==0);
    assert(uni_file_modified_ns(rd,&nanos)==0 && nanos==expected);
    assert(read(rd,&byte,1)==1 && byte=='b');
    assert(uni_file_modified_ns(dir,&nanos)==-2 && nanos==expected);
    /* The directory slot now refers to the original file and its cursor. */
    assert(dup2(rd,dir)==dir && close(rd)==0);
    assert(uni_file_modified_ns(rd,&nanos)==-1 && nanos==expected);
    assert(uni_file_modified_ns(dir,&nanos)==0 && nanos==expected);
    assert(read(dir,&byte,1)==1 && byte=='c');
    assert(close(dir)==0 && close(wr)==0);
    assert(uni_file_modified_ns(-1,&nanos)==-1 && nanos==expected);
}
#endif

int main(int argc, char **argv) {
    conversions();
#if !defined(_WIN32)
    if (argc>1 && !strcmp(argv[1],"overflow")) held_overflow();
    else if (argc>1) held_file(strtoll(argv[1],0,10));
#elif defined(_MSC_VER)
    if (argc>1) held_file(strtoll(argv[1],0,10));
#else
    (void)argv;
    (void)argc;
    puts("conversion-only");
    return 0;
#endif
    puts("ok");
    return 0;
}
#endif
