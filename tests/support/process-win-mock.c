/* Exercise ownership and failure paths without a Windows SDK. All borrowed
   handles are different from those returned by the mock. */
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <wchar.h>

typedef void *HANDLE;
typedef wchar_t WCHAR;
typedef int BOOL;
typedef uint32_t DWORD;
typedef size_t SIZE_T;
typedef struct { DWORD cb, dwFlags; HANDLE hStdInput, hStdOutput, hStdError; } STARTUPINFOW;
typedef struct { STARTUPINFOW StartupInfo; void *lpAttributeList; } STARTUPINFOEXW;
typedef struct { HANDLE hProcess, hThread; } PROCESS_INFORMATION;
#define INVALID_HANDLE_VALUE ((HANDLE)(intptr_t)-1)
enum { FALSE, TRUE, ERROR_INVALID_PARAMETER, ERROR_NOT_ENOUGH_MEMORY, DUPLICATE_SAME_ACCESS, FILE_GENERIC_WRITE,
       PROC_THREAD_ATTRIBUTE_HANDLE_LIST, STARTF_USESTDHANDLES, EXTENDED_STARTUPINFO_PRESENT, CREATE_UNICODE_ENVIRONMENT = 1024 };
static char objects[12];
static HANDLE streams[3]={objects,objects+1,objects+2};
static int fault, step, allocated, initialized, live[12];
static DWORD last;
static BOOL proceed(void) { last=1234; return ++step!=fault; }
static DWORD GetLastError(void) { return last; }
static void SetLastError(DWORD error) { last=error; }
static HANDLE GetCurrentProcess(void) { return objects+10; }
static HANDLE GetProcessHeap(void) { return objects+11; }
static BOOL DuplicateHandle(HANDLE src, HANDLE file, HANDLE dst, HANDLE *out,
                            DWORD access, BOOL inherit, DWORD flags) {
    assert(src==GetCurrentProcess() && dst==src);
    assert(file==streams[step] && inherit);
    assert(access==(step ? FILE_GENERIC_WRITE : 0));
    assert(flags==(step ? 0 : DUPLICATE_SAME_ACCESS));
    if (!proceed()) return FALSE;
    live[step+2]=1;
    *out=objects+step+2;
    return TRUE;
}
static BOOL InitializeProcThreadAttributeList(void *list, DWORD n, DWORD flags, SIZE_T *size) {
    assert(n==1 && !flags);
    if (!proceed()) return FALSE;
    if (!list) { *size=50; return FALSE; }
    assert(list==objects+6 && allocated && *size==50);
    initialized=1;
    return TRUE;
}
static void *HeapAlloc(HANDLE heap, DWORD flags, SIZE_T size) {
    assert(heap==GetProcessHeap() && !flags && size==50);
    if (!proceed()) return NULL;
    allocated=1;
    return objects+6;
}
static BOOL UpdateProcThreadAttribute(void *list, DWORD flags, DWORD key, HANDLE *handles,
                                      SIZE_T size, void *previous, void *length) {
    assert(initialized && list==objects+6 && !flags && !previous && !length);
    assert(key==PROC_THREAD_ATTRIBUTE_HANDLE_LIST && size==3*sizeof(HANDLE));
    for (int i=0; i<3; ++i) assert(handles[i]==objects+3+i && live[i+3]);
    return proceed();
}
static WCHAR *expected_environment;
static BOOL CreateProcessW(const WCHAR *app, WCHAR *line, void *p, void *t, BOOL inherit,
                           DWORD flags, void *env, void *dir, STARTUPINFOW *info,
                           PROCESS_INFORMATION *child) {
    assert(!wcscmp(app,L"C:\\child.exe") && !wcscmp(line,L"child args"));
    assert(!p && !t && env==expected_environment && !dir && inherit);
    assert(flags==(EXTENDED_STARTUPINFO_PRESENT | (env ? CREATE_UNICODE_ENVIRONMENT : 0)));
    assert(info->cb==sizeof(STARTUPINFOEXW) && info->dwFlags==STARTF_USESTDHANDLES);
    assert(info->hStdInput==objects+3 && info->hStdOutput==objects+4 && info->hStdError==objects+5);
    assert(((STARTUPINFOEXW *)info)->lpAttributeList==objects+6 && initialized);
    if (!proceed()) return FALSE;
    child->hProcess=objects+7;
    child->hThread=objects+8;
    live[7]=live[8]=1;
    return TRUE;
}
static void DeleteProcThreadAttributeList(void *list) {
    assert(initialized && list==objects+6);
    initialized=0;
    last=99;
}
static void HeapFree(HANDLE heap, DWORD flags, void *list) {
    assert(heap==GetProcessHeap() && !flags && list==objects+6 && !initialized && allocated);
    allocated=0;
    last=99;
}
static void CloseHandle(HANDLE handle) {
    ptrdiff_t index=(char *)handle-objects;
    assert(index>=3 && index<=8 && live[index]);
    live[index]=0;
    last=99;
}
#include "c_process_windows_spawn.h"
int main(void) {
    WCHAR line[]=L"child args";
    for (fault=1; fault<=9; ++fault) {
        step=0;
        HANDLE child=uni_process_windows_spawn(L"C:\\child.exe",line,streams);
        if (fault<=8) {
            assert(!child && step==fault);
            assert(last==(fault==5 ? ERROR_NOT_ENOUGH_MEMORY : 1234));
        } else {
            assert(step==8 && child==objects+7);
            CloseHandle(child);
        }
        assert(!allocated && !initialized);
        for (int i=0; i<12; ++i) assert(!live[i]);
    }
    step=0;
    WCHAR entries[]=L"X=x\0";
    expected_environment=entries;
    HANDLE child=uni_process_windows_spawn_env(L"C:\\child.exe",line,streams,entries);
    assert(step==8 && child==objects+7);
    CloseHandle(child);
    step=0;
    streams[2]=INVALID_HANDLE_VALUE;
    assert(!uni_process_windows_spawn(L"C:\\child.exe",line,streams));
    assert(step==2 && !live[3] && !live[4] && last==ERROR_INVALID_PARAMETER);
}
