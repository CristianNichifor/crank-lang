/* Windows launcher, after windows.h. Only for a caller that has checked
   process authority and resolved a trusted absolute executable. The encoded
   command line is mutable. Borrow the three handles, returning ownership of
   just the process handle on success. Never retry with unrestricted handles.

   As with other Win32 launchers, the host must not concurrently launch an
   unrelated child inheriting every handle while our duplicates are live. */
static HANDLE uni_process_windows_spawn_env(const WCHAR *application, WCHAR *line,
                                         const HANDLE streams[3], WCHAR *environment) {
    STARTUPINFOEXW startup={0};
    PROCESS_INFORMATION child={0};
    HANDLE inherited[3]={0};
    int copied=0;
    HANDLE current=GetCurrentProcess();
    SIZE_T size=0;
    BOOL initialized=FALSE, launched=FALSE;
    DWORD error=ERROR_INVALID_PARAMETER;
    if (!application || !*application || !line || !*line) goto done;
    for (; copied<3; ++copied) {
        if (!streams[copied] || streams[copied]==INVALID_HANDLE_VALUE) goto done;
        /* Preserve the caller's stdin access. The two captures are our
           files or write pipes. The child never needs their read access. */
        DWORD access=copied ? FILE_GENERIC_WRITE : 0;
        DWORD options=copied ? 0 : DUPLICATE_SAME_ACCESS;
        if (!DuplicateHandle(current,streams[copied],current,&inherited[copied],access,TRUE,options)) {
            error=GetLastError();
            goto done;
        }
    }

    /* The sizing call fails with ERROR_INSUFFICIENT_BUFFER on success. */
    InitializeProcThreadAttributeList(NULL,1,0,&size);
    if (!size) { error=GetLastError(); goto done; }
    startup.lpAttributeList=HeapAlloc(GetProcessHeap(),0,size);
    if (!startup.lpAttributeList) { error=ERROR_NOT_ENOUGH_MEMORY; goto done; }
    initialized=InitializeProcThreadAttributeList(startup.lpAttributeList,1,0,&size);
    if (!initialized || !UpdateProcThreadAttribute(startup.lpAttributeList,0,
            PROC_THREAD_ATTRIBUTE_HANDLE_LIST,inherited,sizeof inherited,NULL,NULL)) {
        error=GetLastError();
        goto done;
    }
    startup.StartupInfo.cb=sizeof startup;
    startup.StartupInfo.dwFlags=STARTF_USESTDHANDLES;
    startup.StartupInfo.hStdInput=inherited[0];
    startup.StartupInfo.hStdOutput=inherited[1];
    startup.StartupInfo.hStdError=inherited[2];
    launched=CreateProcessW(application,line,NULL,NULL,TRUE,EXTENDED_STARTUPINFO_PRESENT |
                            (environment ? CREATE_UNICODE_ENVIRONMENT : 0),environment,NULL,&startup.StartupInfo,&child);
    if (!launched) error=GetLastError();
done:
    if (initialized) DeleteProcThreadAttributeList(startup.lpAttributeList);
    if (startup.lpAttributeList) HeapFree(GetProcessHeap(),0,startup.lpAttributeList);
    for (int i=0; i<copied; ++i) CloseHandle(inherited[i]);
    if (!launched) { SetLastError(error); return NULL; }
    CloseHandle(child.hThread);
    return child.hProcess;
}

static inline HANDLE uni_process_windows_spawn(const WCHAR *application, WCHAR *line,
                                                const HANDLE streams[3]) {
    return uni_process_windows_spawn_env(application,line,streams,NULL);
}
