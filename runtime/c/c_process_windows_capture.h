/* Private probe after windows.h, c_process_windows_args.h and
   c_process_windows_spawn.h. The caller checks authority, resolves the
   executable and supplies disjoint storage. Only the child reads stdin.
   Never wait for pipe EOF: a descendant may still own a writer. */
#include <string.h>

typedef struct {
    uint8_t *data;
    size_t capacity, used;
    BOOL truncated;
} uni_process_stream;

typedef struct {
    DWORD error, exit_code;
    /* On timeout or a failure while the process may still be running,
       the caller takes this handle and must close it. Never replay. */
    HANDLE unfinished;
} uni_process_result;

/* These are private byte pipes with one reader. While the child runs, take
   one chunk per turn so a busy stream cannot starve the other. Once the
   direct child exits, take only the bytes available at this last peek. */
static DWORD uni_process_drain(HANDLE pipe, uni_process_stream *stream, BOOL final, BOOL *progress) {
    DWORD ready;
    if (!PeekNamedPipe(pipe,NULL,0,NULL,&ready,NULL)) {
        DWORD error=GetLastError();
        return error==ERROR_BROKEN_PIPE ? 0 : error;
    }
    uint8_t chunk[4096];
    while (ready) {
        DWORD got, amount=ready>sizeof chunk ? (DWORD)sizeof chunk : ready;
        if (!ReadFile(pipe,chunk,amount,&got,NULL)) return GetLastError();
        if (!got || got>amount) return ERROR_READ_FAULT;
        size_t left=stream->capacity-stream->used;
        size_t keep=got<left ? got : left;
        if (keep) memcpy(stream->data+stream->used,chunk,keep);
        stream->used+=keep;
        if (keep<got) stream->truncated=TRUE;
        *progress=TRUE;
        if (!final) break;
        ready-=got;
    }
    return 0;
}

static uni_process_result uni_process_windows_capture(
        const WCHAR *application, HANDLE input, const uint8_t *command, size_t bytes,
        uint16_t *words, uint16_t *line, size_t units, uni_process_stream output[2],
        DWORD timeout_ms) {
    uni_process_result result={0};
    HANDLE readers[2], streams[3]={input,0,0}, child=0;
    int opened=0;
    for (int i=0; i<2; ++i) {
        output[i].used=0;
        output[i].truncated=FALSE;
    }
    if (!uni_process_windows_command(command,bytes,words,units,line,units)) {
        result.error=ERROR_INVALID_PARAMETER;
        return result;
    }
    for (; opened<2; ++opened) {
        if (!CreatePipe(&readers[opened],&streams[opened+1],NULL,4096)) {
            /* Failed CreatePipe outputs are unspecified. */
            result.error=GetLastError();
            goto done;
        }
    }
    child=uni_process_windows_spawn(application,(WCHAR *)line,streams);
    if (!child) { result.error=GetLastError(); goto done; }
    for (int i=1; i<=2; ++i) {
        CloseHandle(streams[i]);
        streams[i]=0;
    }

    ULONGLONG start=GetTickCount64();
    DWORD delay=0;
    for (;;) {
        DWORD status=WaitForSingleObject(child,delay);
        if (status==WAIT_FAILED) { result.error=GetLastError(); break; }
        BOOL final=status==WAIT_OBJECT_0, progress=FALSE;
        if (final) {
            if (!GetExitCodeProcess(child,&result.exit_code)) result.error=GetLastError();
            CloseHandle(child);
            child=0;
            if (result.error) break;
        }
        for (int i=0; i<2; ++i) {
            result.error=uni_process_drain(readers[i],&output[i],final,&progress);
            if (result.error) goto done;
        }
        if (final) break;
        ULONGLONG elapsed=GetTickCount64()-start;
        if (elapsed>=timeout_ms) { result.error=ERROR_TIMEOUT; break; }
        DWORD remaining=timeout_ms-(DWORD)elapsed;
        delay=progress ? 0 : remaining<5 ? remaining : 5;
    }
done:
    for (int i=0; i<opened; ++i) {
        if (streams[i+1]) CloseHandle(streams[i+1]);
        CloseHandle(readers[i]);
    }
    result.unfinished=child;
    return result;
}
