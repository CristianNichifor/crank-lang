#define _WIN32_WINNT 0x0601
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "c_process_windows_args.h"
#include "c_process_windows_spawn.h"
#include "c_process_windows_capture.h"

static HANDLE capture(const WCHAR *name) {
    HANDLE file=CreateFileW(name,GENERIC_READ|GENERIC_WRITE,0,NULL,CREATE_NEW,
                            FILE_ATTRIBUTE_TEMPORARY|FILE_FLAG_DELETE_ON_CLOSE,NULL);
    assert(file!=INVALID_HANDLE_VALUE);
    return file;
}
static void check(HANDLE file, const char *expected) {
    char text[8];
    DWORD got, flags;
    assert(GetHandleInformation(file,&flags) && !(flags&HANDLE_FLAG_INHERIT));
    assert(SetFilePointer(file,0,NULL,FILE_BEGIN)==0);
    assert(ReadFile(file,text,sizeof text,&got,NULL));
    assert(got==strlen(expected) && !memcmp(text,expected,got));
    assert(CloseHandle(file));
}
int main(int argc, char **argv) {
    if (argc==2 && !strcmp(argv[1],"sleep")) {
        Sleep(5000);
        return 12;
    }
    if (argc==2 && !strcmp(argv[1],"bulk")) {
        /* Fill stderr first and then stdout, well past either pipe quota. */
        char block[16384];
        DWORD sent;
        for (int i=0; i<2; ++i) {
            memset(block,i ? 'O' : 'E',sizeof block);
            HANDLE pipe=GetStdHandle(i ? STD_OUTPUT_HANDLE : STD_ERROR_HANDLE);
            for (int j=0; j<16; ++j)
                assert(WriteFile(pipe,block,sizeof block,&sent,NULL) && sent==sizeof block);
        }
        ExitProcess(0xffffffffu);
    }
    if (argc>1) {
        assert(argc==3 && !strcmp(argv[1],"quoted word"));
        /* If an unrelated inheritable event leaked, the parent will see it. */
        HANDLE event=(HANDLE)(uintptr_t)strtoull(argv[2],NULL,10);
        SetEvent(event);
        assert(getchar()=='X');
        assert(printf("out")==3 && fprintf(stderr,"err")==3);
        return 17;
    }
    WCHAR path[32768];
    DWORD length=GetModuleFileNameW(NULL,path,32768), count;
    assert(length && length<32768);
    SECURITY_ATTRIBUTES security={sizeof security,NULL,TRUE};
    HANDLE event=CreateEventW(&security,TRUE,FALSE,NULL);
    assert(event);
    HANDLE files[3]={capture(L"input"),capture(L"output"),capture(L"error")};
    assert(WriteFile(files[0],"X",1,&count,NULL) && count==1);
    assert(SetFilePointer(files[0],0,NULL,FILE_BEGIN)==0);
    char raw[128]="probe.exe\0quoted word";
    size_t offset=sizeof "probe.exe\0quoted word";
    int n=snprintf(raw+offset,sizeof raw-offset,"%llu",(unsigned long long)(uintptr_t)event);
    assert(n>0 && (size_t)n<sizeof raw-offset);
    uint16_t words[128], line[128];
    assert(uni_process_windows_command((const uint8_t *)raw,offset+n+1,words,128,line,128));
    HANDLE child=uni_process_windows_spawn(path,(WCHAR *)line,files);
    assert(child && WaitForSingleObject(child,10000)==WAIT_OBJECT_0);
    DWORD code;
    assert(GetExitCodeProcess(child,&code) && code==17);
    assert(CloseHandle(child));
    assert(WaitForSingleObject(event,0)==WAIT_TIMEOUT && CloseHandle(event));
    uint8_t prefix[10]={0};
    uni_process_stream output[2]={{prefix,9,0,FALSE},{NULL,0,0,FALSE}};
    const uint8_t bulk[]="probe.exe\0bulk";
    uni_process_result result=uni_process_windows_capture(path,files[0],bulk,sizeof bulk,
                                                          words,line,128,output,10000,NULL);
    assert(!result.error && !result.unfinished && result.exit_code==0xffffffffu);
    assert(output[0].truncated && output[1].truncated);
    assert(output[0].used==9 && !output[1].used && !memcmp(prefix,"OOOOOOOOO",10));
    HANDLE cancel=CreateEventW(NULL,TRUE,TRUE,NULL);
    assert(cancel);
    const uint8_t slow[]="probe.exe\0sleep";
    result=uni_process_windows_capture(path,files[0],slow,sizeof slow,
                                       words,line,128,output,10000,cancel);
    assert(result.error==ERROR_CANCELLED && !result.unfinished);
    assert(!output[0].used && !output[0].truncated && !output[1].truncated);
    assert(WaitForSingleObject(cancel,0)==WAIT_OBJECT_0 && ResetEvent(cancel));
    result=uni_process_windows_capture(path,files[0],slow,sizeof slow,
                                       words,line,128,output,0,cancel);
    assert(result.error==ERROR_TIMEOUT && result.unfinished);
    assert(!uni_process_windows_reap(&result,TRUE,5000));
    assert(result.error==ERROR_TIMEOUT && !result.unfinished && result.exit_code==ERROR_CANCELLED);
    assert(!uni_process_windows_reap(&result,TRUE,0));
    assert(CloseHandle(cancel));
    check(files[0],"X");
    check(files[1],"out");
    check(files[2],"err");
}
