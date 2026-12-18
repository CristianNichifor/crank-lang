/* Sequential twin of main.crk. Open both files once, then read one chunk from
   each in source order. The same byte markers and EOF checks validate the I/O. */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

#define CHUNK 262144
#define PAIRS 128

static ssize_t read_some(int file, unsigned char *data) {
    ssize_t count;
    do count=read(file,data,CHUNK); while (count<0 && errno==EINTR);
    return count;
}

int main(void) {
    int left=open("left",O_RDONLY), right=open("right",O_RDONLY);
    unsigned char *a=calloc(CHUNK,1), *b=calloc(CHUNK,1);
    if (left<0 || right<0 || !a || !b) return 1;
    uint64_t total=0;
    for (unsigned round=0; round<PAIRS; ++round) {
        a[CHUNK-1]=b[CHUNK-1]=0;
        ssize_t first=read_some(left,a);
        ssize_t second=read_some(right,b);
        if (first<0 || second<0 || !a[CHUNK-1] || !b[CHUNK-1]) return 1;
        uint64_t left_sum=a[0]+a[CHUNK/2]+a[CHUNK-1];
        uint64_t right_sum=b[0]+b[CHUNK/2]+b[CHUNK-1];
        total+=(round+1)*(left_sum+3*right_sum);
    }
    if (read_some(left,a)!=0 || read_some(right,b)!=0) return 1;
    printf("%u %llu\n",(unsigned)(PAIRS*CHUNK*2),(unsigned long long)total);
    free(a); free(b);
    close(left); close(right);
    return 0;
}
