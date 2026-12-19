#define _DEFAULT_SOURCE 1
#define _DARWIN_C_SOURCE 1
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "c_runtime.h"
#include "c_files_runtime.h"
#include "c_dir_runtime.h"
#include "c_file_update_runtime.h"

int main(int argc, char **argv) {
    assert(argc==4);
    int directory=atoi(argv[1]), file=-42;
    int status=uni_open_locked_update(directory,atoi(argv[2]),(const unsigned char *)argv[3],
                                      (unsigned)strlen(argv[3]),&file);
    assert(fcntl(directory,F_GETFD)>=0);
    if (status==UNI_LOCK_ACQUIRED) {
        char first;
        assert(file>2 && (fcntl(file,F_GETFD)&FD_CLOEXEC));
        assert(lseek(file,0,SEEK_CUR)==0);
        assert(read(file,&first,1)==1 && first=='a');
        assert(write(file,"X",1)==1);
        assert(uni_file_close(file)==0);
        assert(fcntl(file,F_GETFD)<0 && errno==EBADF);
    } else assert(file==-42);
    printf("%d\n",status);
}
