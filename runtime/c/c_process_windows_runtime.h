/* Private Windows lowering of host_process_run after the process right check.
   Use seekable binary captures, preserving the ordinary two-descriptor ABI. */
#include <wchar.h>

typedef struct {
    uint16_t words[UNI_PROCESS_LINE_UNITS], line[UNI_PROCESS_LINE_UNITS];
    WCHAR path[32768], candidate[32768], absolute[32768];
} uni_process_workspace;

static int uni_process_windows_error(DWORD error) {
    if (error==ERROR_FILE_NOT_FOUND || error==ERROR_PATH_NOT_FOUND || error==ERROR_DIRECTORY) return -4;
    if (error==ERROR_ACCESS_DENIED || error==ERROR_PRIVILEGE_NOT_HELD) return -5;
    return -1;
}

/* Pass an explicit absolute application to CreateProcessW. Never search the
   current directory implicitly or delegate a script to a command processor. */
static int uni_process_resolve(uni_process_workspace *work) {
    const WCHAR *program=(const WCHAR *)work->words;
    const WCHAR *base=program;
    for (const WCHAR *p=program; *p; ++p) {
        if (*p==L':' && p!=program+1) return -1;
        if (*p==L'/' || *p==L'\\' || *p==L':') base=p+1;
    }
    if (!*base) return -4;
    const WCHAR *suffix=wcsrchr(base,L'.');
    if (suffix && _wcsicmp(suffix,L".exe")) return -1;
    size_t length=wcslen(program);
    const WCHAR *next=NULL;
    if (base==program) {
        DWORD n=GetEnvironmentVariableW(L"PATH",work->path,32768);
        if (!n) return -4;
        if (n>=32768) return -1;
        next=work->path;
    }
    do {
        const WCHAR *dir=next;
        size_t used=0;
        if (dir) {
            if (*dir==L'"') {
                const WCHAR *end=wcschr(++dir,L'"');
                if (!end || (end[1] && end[1]!=L';')) return -1;
                used=end-dir;
                next=end[1] ? end+2 : NULL;
            } else {
                used=wcscspn(dir,L";");
                next=dir[used] ? dir+used+1 : NULL;
            }
            if (!used) continue;
            memcpy(work->candidate,dir,used*sizeof(WCHAR));
            if (dir[used-1]!=L'\\' && dir[used-1]!=L'/') work->candidate[used++]=L'\\';
        }
        if (used+length+(suffix ? 0 : 4)>=32768) return -1;
        memcpy(work->candidate+used,program,length*sizeof(WCHAR));
        if (!suffix) memcpy(work->candidate+used+length,L".exe",5*sizeof(WCHAR));
        else work->candidate[used+length]=0;
        DWORD n=GetFullPathNameW(work->candidate,32768,work->absolute,NULL);
        if (!n || n>=32768) return -1;
        DWORD flags=GetFileAttributesW(work->absolute);
        if (flags!=INVALID_FILE_ATTRIBUTES) {
            if (!(flags&FILE_ATTRIBUTE_DIRECTORY)) return 0;
        } else {
            int error=uni_process_windows_error(GetLastError());
            if (error!=-4) return error;
        }
    } while (next);
    return -4;
}

static int uni_process_capture(uni_process_workspace *work, unsigned stream) {
    DWORD n=GetEnvironmentVariableW(L"TMPDIR",work->path,32768);
    if (!n) n=GetTempPathW(32768,work->path);
    if (!n || n>=32768-64) return -1;
    if (work->path[n-1]!=L'\\' && work->path[n-1]!=L'/') work->path[n++]=L'\\';
    for (unsigned i=0; i<128; ++i) {
        if (swprintf(work->path+n,64,L"crank-%lu-%lu-%u-%u.tmp",GetCurrentProcessId(),GetCurrentThreadId(),stream,i)<0)
            return -1;
        HANDLE file=CreateFileW(work->path,GENERIC_READ|GENERIC_WRITE,0,NULL,CREATE_NEW,
                                FILE_ATTRIBUTE_TEMPORARY|FILE_FLAG_DELETE_ON_CLOSE,NULL);
        if (file!=INVALID_HANDLE_VALUE) {
            int fd=_open_osfhandle((intptr_t)file,_O_BINARY|_O_RDONLY);
            if (fd<0) CloseHandle(file);
            return fd;
        }
        if (GetLastError()!=ERROR_FILE_EXISTS) break;
    }
    return -1;
}

static uni_i32 uni_process_run(const uni_u8 *words, uni_u64 length, uni_u8 *handles, uni_u64 room) {
    if (room<8 || !length || length>3*UNI_PROCESS_LINE_UNITS || words[length-1]) return -1;
    if (!words[0]) return -4;
    uni_process_workspace *work=malloc(sizeof *work);
    if (!work) return -1;
    int out=-1, err=-1, status=-1;
    if (!uni_process_windows_command(words,(size_t)length,work->words,UNI_PROCESS_LINE_UNITS,
                                     work->line,UNI_PROCESS_LINE_UNITS)) goto done;
    status=uni_process_resolve(work);
    if (status) goto done;
    status=-1;
    out=uni_process_capture(work,1);
    if (out<0) goto done;
    err=uni_process_capture(work,2);
    if (err<0) goto done;
    HANDLE streams[3]={GetStdHandle(STD_INPUT_HANDLE),(HANDLE)_get_osfhandle(out),(HANDLE)_get_osfhandle(err)};
    HANDLE child=uni_process_windows_spawn(work->absolute,(WCHAR *)work->line,streams);
    if (!child) { status=uni_process_windows_error(GetLastError()); goto done; }
    DWORD code;
    BOOL finished=WaitForSingleObject(child,INFINITE)==WAIT_OBJECT_0 && GetExitCodeProcess(child,&code);
    CloseHandle(child);
    if (!finished || code>0x7fffffff || _lseeki64(out,0,SEEK_SET)<0 || _lseeki64(err,0,SEEK_SET)<0) goto done;
    for (int i=0; i<4; ++i) {
        handles[i]=(uni_u8)((unsigned)out>>(8*i));
        handles[4+i]=(uni_u8)((unsigned)err>>(8*i));
    }
    out=err=-1;
    status=(int)code;
done:
    if (out>=0) _close(out);
    if (err>=0) _close(err);
    free(work);
    return status;
}
