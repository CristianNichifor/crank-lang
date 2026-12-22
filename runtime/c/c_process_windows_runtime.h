/* Windows lowering of host_process_run after the process right check.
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

/* Transfer ownership to a binary descriptor outside the three standard
   slots. A host may have closed any of them. Keep low slots occupied until
   the CRT gives us a higher one, then restore them to the closed state. */
static int uni_process_descriptor(HANDLE file) {
    int reserved[3], used=0, fd;
    HANDLE self=GetCurrentProcess();
    for (;;) {
        fd=_open_osfhandle((intptr_t)file,_O_BINARY|_O_RDONLY);
        if (fd<0) { CloseHandle(file); break; }
        if (fd>2) break;
        reserved[used++]=fd;
        HANDLE copy;
        if (!DuplicateHandle(self,file,self,&copy,0,FALSE,DUPLICATE_SAME_ACCESS)) {
            fd=-1;
            break;
        }
        file=copy;
    }
    while (used) _close(reserved[--used]);
    return fd;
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
        if (file!=INVALID_HANDLE_VALUE) return uni_process_descriptor(file);
        if (GetLastError()!=ERROR_FILE_EXISTS) break;
    }
    return -1;
}

static uni_i32 uni_process_run(const uni_u8 *words, uni_u64 length, uni_u8 *handles, uni_u64 room) {
    uni_u64 env_size=0;
    if (room==28) {
        uni_u64 split=0;
        for (int i=19; i>=12; --i) split=(split<<8)|handles[i];
        if (!split || split>length || length-split>3*UNI_PROCESS_LINE_UNITS || words[length-1]) return -1;
        env_size=length-split;
        length=split;
    }
    if (room<8 || !length || length>3*UNI_PROCESS_LINE_UNITS || words[length-1]) return -1;
    if (room==24) return -1; /* Isolated Linux session requested. */
    if (!words[0]) return -4;
    DWORD timeout_ms=INFINITE;
    if (room==12 || room==20 || room==28) {
        if (handles[11]&128) return -1;
        timeout_ms=handles[8]|(handles[9]<<8)|(handles[10]<<16)|(handles[11]<<24);
    }
    uni_process_workspace *work=malloc(sizeof *work);
    if (!work) return -1;
    int out=-1, err=-1, status=-1;
    WCHAR *environment=NULL;
    HANDLE empty=NULL, input=GetStdHandle(STD_INPUT_HANDLE);
    if (!uni_process_windows_command(words,(size_t)length,work->words,UNI_PROCESS_LINE_UNITS,
                                     work->line,UNI_PROCESS_LINE_UNITS)) goto done;
    if (room==28) {
        if (!wcspbrk((WCHAR *)work->words,L"/\\")) goto done;
        environment=calloc((size_t)env_size+2,sizeof *environment);
        if (!environment) goto done;
        if (env_size && !MultiByteToWideChar(CP_UTF8,MB_ERR_INVALID_CHARS,
            (const char *)words+length,(int)env_size,environment,(int)env_size)) goto done;
    }
    status=uni_process_resolve(work);
    if (status) goto done;
    status=-1;
    if (!input || input==INVALID_HANDLE_VALUE) {
        input=CreateFileW(L"NUL",GENERIC_READ,FILE_SHARE_READ|FILE_SHARE_WRITE,NULL,OPEN_EXISTING,0,NULL);
        if (input==INVALID_HANDLE_VALUE) goto done;
        empty=input;
    }
    out=uni_process_capture(work,1);
    if (out<0) goto done;
    err=uni_process_capture(work,2);
    if (err<0) goto done;
    HANDLE streams[3]={input,(HANDLE)_get_osfhandle(out),(HANDLE)_get_osfhandle(err)};
    HANDLE child=uni_process_windows_spawn_env(work->absolute,(WCHAR *)work->line,streams,environment);
    if (!child) { status=uni_process_windows_error(GetLastError()); goto done; }
    DWORD code;
    DWORD waited=WaitForSingleObject(child,timeout_ms);
    if (waited!=WAIT_OBJECT_0) {
        /* TerminateProcess is asynchronous. Keep the handle until exit is
           observed, also if the child exited between timeout and termination. */
        BOOL stopped=TerminateProcess(child,1);
        DWORD reason=stopped ? ERROR_SUCCESS : GetLastError();
        DWORD reaped=WaitForSingleObject(child,INFINITE);
        if (CloseHandle(child) && waited==WAIT_TIMEOUT && reaped==WAIT_OBJECT_0 &&
            (stopped || reason==ERROR_ACCESS_DENIED)) status=-6;
        goto done;
    }
    BOOL finished=GetExitCodeProcess(child,&code);
    if (!CloseHandle(child) || !finished || code>0x7fffffff || _lseeki64(out,0,SEEK_SET)<0 || _lseeki64(err,0,SEEK_SET)<0) goto done;
    for (int i=0; i<4; ++i) {
        handles[i]=(uni_u8)((unsigned)out>>(8*i));
        handles[4+i]=(uni_u8)((unsigned)err>>(8*i));
    }
    out=err=-1;
    status=(int)code;
done:
    if (empty && !CloseHandle(empty) && status==-6) status=-1;
    if (out>=0 && _close(out)<0) status=-1;
    if (err>=0 && _close(err)<0) status=-1;
    free(environment);
    free(work);
    return status;
}
