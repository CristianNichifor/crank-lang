/* process.run_inherit, emitted only for programs that call it, after the
   runtime of the system. The child gets the standard streams of this program. */
#ifdef _WIN32
/* As uni_process_windows_spawn_env, but every stream keeps its access: a child
   asks a console handle for its mode, which needs the right to read. */
static HANDLE uni_process_windows_spawn_same(const WCHAR *application, WCHAR *line, const HANDLE streams[3]) {
    STARTUPINFOEXW startup={0};
    PROCESS_INFORMATION child={0};
    HANDLE inherited[3]={0}, current=GetCurrentProcess();
    SIZE_T size=0;
    int copied=0;
    BOOL initialized=FALSE, launched=FALSE;
    for (; copied<3; ++copied)
        if (!DuplicateHandle(current,streams[copied],current,&inherited[copied],0,TRUE,DUPLICATE_SAME_ACCESS)) goto done;
    /* The sizing call fails with ERROR_INSUFFICIENT_BUFFER on success. */
    InitializeProcThreadAttributeList(NULL,1,0,&size);
    startup.lpAttributeList=size ? malloc(size) : NULL;
    if (!startup.lpAttributeList) { SetLastError(ERROR_NOT_ENOUGH_MEMORY); goto done; }
    initialized=InitializeProcThreadAttributeList(startup.lpAttributeList,1,0,&size);
    if (!initialized || !UpdateProcThreadAttribute(startup.lpAttributeList,0,PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                                   inherited,sizeof inherited,NULL,NULL)) goto done;
    startup.StartupInfo.cb=sizeof startup;
    startup.StartupInfo.dwFlags=STARTF_USESTDHANDLES;
    startup.StartupInfo.hStdInput=inherited[0];
    startup.StartupInfo.hStdOutput=inherited[1];
    startup.StartupInfo.hStdError=inherited[2];
    launched=CreateProcessW(application,line,NULL,NULL,TRUE,EXTENDED_STARTUPINFO_PRESENT,NULL,NULL,
                            &startup.StartupInfo,&child);
done:;
    DWORD error=GetLastError();
    if (initialized) DeleteProcThreadAttributeList(startup.lpAttributeList);
    free(startup.lpAttributeList);
    for (int i=0; i<copied; ++i) CloseHandle(inherited[i]);
    if (!launched) { SetLastError(error); return NULL; }
    CloseHandle(child.hThread);
    return child.hProcess;
}

static uni_i32 uni_process_inherit(const uni_u8 *words, uni_u64 length) {
    if (!length || length>3*UNI_PROCESS_LINE_UNITS || words[length-1]) return -1;
    if (!words[0]) return -4;
    /* What this program wrote so far comes before what the child writes. */
    if (fflush(stdout) || fflush(stderr)) return -1;
    uni_process_workspace *work=malloc(sizeof *work);
    if (!work) return -1;
    static const DWORD slots[3]={STD_INPUT_HANDLE,STD_OUTPUT_HANDLE,STD_ERROR_HANDLE};
    HANDLE streams[3], empty=NULL, child;
    DWORD code;
    int status=-1;
    if (!uni_process_windows_command(words,(size_t)length,work->words,UNI_PROCESS_LINE_UNITS,
                                     work->line,UNI_PROCESS_LINE_UNITS)) goto done;
    status=uni_process_resolve(work);
    if (status) goto done;
    status=-1;
    for (int i=0; i<3; ++i) {
        streams[i]=GetStdHandle(slots[i]);
        if (streams[i] && streams[i]!=INVALID_HANDLE_VALUE) continue;
        if (!empty) empty=CreateFileW(L"NUL",GENERIC_READ|GENERIC_WRITE,FILE_SHARE_READ|FILE_SHARE_WRITE,
                                      NULL,OPEN_EXISTING,0,NULL);
        if (empty==INVALID_HANDLE_VALUE) { empty=NULL; goto done; }
        streams[i]=empty;
    }
    child=uni_process_windows_spawn_same(work->absolute,(WCHAR *)work->line,streams);
    if (!child) { status=uni_process_windows_error(GetLastError()); goto done; }
    if (WaitForSingleObject(child,INFINITE)==WAIT_OBJECT_0 && GetExitCodeProcess(child,&code) && code<=0x7fffffff)
        status=(int)code;
    CloseHandle(child);
done:
    if (empty) CloseHandle(empty);
    free(work);
    return status;
}
#else
static uni_i32 uni_process_inherit(const uni_u8 *words, uni_u64 length) {
    if (!length || length>(1u<<30) || words[length-1]) return -1;
    if (!words[0]) return -4;
    /* What this program wrote so far comes before what the child writes. */
    if (fflush(stdout) || fflush(stderr)) return -1;
    size_t count=0, k=0;
    for (uni_u64 i=0; i<length; i++) count+=words[i]==0;
    char **argv=malloc((count+1)*sizeof *argv);
    if (!argv) return -1;
    for (size_t at=0; at<length; at+=strlen((char *)words+at)+1) argv[k++]=(char *)words+at;
    argv[k]=NULL;
    pid_t child;
    int status=0, cause=posix_spawnp(&child,argv[0],NULL,NULL,argv,environ);
    free(argv);
    if (cause) return cause==ENOENT || cause==ENOTDIR ? -4 : cause==EACCES || cause==EPERM ? -5 : -1;
    if (uni_process_wait(child,&status,-1,NULL,0,0)) return -1;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128+WTERMSIG(status);
}
#endif
