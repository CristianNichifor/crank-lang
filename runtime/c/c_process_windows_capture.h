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
    /* The caller owns any handle left here, including when exit was
       observed but status or close failed. Never replay. */
    HANDLE unfinished;
    BOOL termination_requested;
} uni_process_result;

/* Only for a signalled child. Preserve ownership until both steps succeed. */
static DWORD uni_process_finish(uni_process_result *result) {
    HANDLE child=result->unfinished;
    if (!GetExitCodeProcess(child,&result->exit_code)) return GetLastError();
    if (!CloseHandle(child)) return GetLastError();
    result->unfinished=0;
    return 0;
}

/* The caller owns the result exclusively. Waiting never implies killing.
   An explicit stop targets only the owned direct child. The original
   capture error survives even if later cleanup fails or needs a retry. */
static DWORD uni_process_windows_reap(uni_process_result *result, BOOL terminate, DWORD wait_ms) {
    HANDLE child=result->unfinished;
    if (!child) return 0;
    if (wait_ms==INFINITE) return ERROR_INVALID_PARAMETER;
    DWORD status=WaitForSingleObject(child,0);
    if (status==WAIT_FAILED) return GetLastError();
    if (status==WAIT_TIMEOUT && terminate && !result->termination_requested) {
        if (TerminateProcess(child,ERROR_CANCELLED)) {
            result->termination_requested=TRUE;
        } else {
            /* Exit can race the stop request. Only a signalled process
               establishes completion, even after ERROR_ACCESS_DENIED. */
            DWORD error=GetLastError();
            if (WaitForSingleObject(child,0)!=WAIT_OBJECT_0) return error;
            status=WAIT_OBJECT_0;
        }
    }
    if (status==WAIT_TIMEOUT) status=WaitForSingleObject(child,wait_ms);
    if (status==WAIT_TIMEOUT) return ERROR_TIMEOUT;
    if (status==WAIT_FAILED) return GetLastError();
    return uni_process_finish(result);
}

/* Borrow a manual-reset event. Its owner keeps it open and does not
   reset it until the call returns. It is never inherited by the child. */
static DWORD uni_process_cancel_check(HANDLE cancel) {
    if (!cancel) return 0;
    DWORD status=WaitForSingleObject(cancel,0);
    if (status==WAIT_FAILED) return GetLastError();
    return status==WAIT_OBJECT_0 ? ERROR_CANCELLED : 0;
}

/* These are private byte pipes with one reader. While the child runs, take
   one chunk per turn so a busy stream cannot starve the other. Once the
   direct child exits, take only the bytes available at this last peek. */
static DWORD uni_process_available(HANDLE pipe, DWORD *ready) {
    if (PeekNamedPipe(pipe,NULL,0,NULL,ready,NULL)) return 0;
    DWORD error=GetLastError();
    *ready=0;
    return error==ERROR_BROKEN_PIPE ? 0 : error;
}

static DWORD uni_process_drain(HANDLE pipe, uni_process_stream *stream, DWORD ready, BOOL final, BOOL *progress) {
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
        DWORD timeout_ms, HANDLE cancel) {
    uni_process_result result={0};
    HANDLE readers[2], streams[3]={input,0,0};
    int opened=0;
    for (int i=0; i<2; ++i) {
        output[i].used=0;
        output[i].truncated=FALSE;
    }
    if (!uni_process_windows_command(command,bytes,words,units,line,units)) {
        result.error=ERROR_INVALID_PARAMETER;
        return result;
    }
    result.error=uni_process_cancel_check(cancel);
    if (result.error) return result;
    for (; opened<2; ++opened) {
        if (!CreatePipe(&readers[opened],&streams[opened+1],NULL,4096)) {
            /* Failed CreatePipe outputs are unspecified. */
            result.error=GetLastError();
            goto done;
        }
    }
    result.error=uni_process_cancel_check(cancel);
    if (result.error) goto done;
    result.unfinished=uni_process_windows_spawn(application,(WCHAR *)line,streams);
    if (!result.unfinished) { result.error=GetLastError(); goto done; }
    for (int i=1; i<=2; ++i) {
        CloseHandle(streams[i]);
        streams[i]=0;
    }

    ULONGLONG start=GetTickCount64();
    DWORD delay=0;
    /* Wait-any selects the lowest signalled index. Completion wins
       over simultaneous cancellation and gets the final drain. */
    HANDLE events[2]={result.unfinished,cancel};
    for (;;) {
        DWORD status=cancel ? WaitForMultipleObjects(2,events,FALSE,delay)
                            : WaitForSingleObject(result.unfinished,delay);
        if (status==WAIT_FAILED) { result.error=GetLastError(); break; }
        if (status==WAIT_OBJECT_0+1) { result.error=ERROR_CANCELLED; break; }
        BOOL final=status==WAIT_OBJECT_0, progress=FALSE;
        DWORD ready[2];
        if (final) {
            result.error=uni_process_finish(&result);
            /* Snapshot both sizes before draining either pipe. A descendant
               may write to stderr while the last stdout bytes are copied.
               Preserve the first error but salvage both prefixes. */
            for (int i=0; i<2; ++i) {
                DWORD error=uni_process_available(readers[i],&ready[i]);
                if (!result.error) result.error=error;
            }
        }
        for (int i=0; i<2; ++i) {
            if (!final) {
                result.error=uni_process_available(readers[i],&ready[i]);
                if (result.error) goto done;
            }
            DWORD error=uni_process_drain(readers[i],&output[i],ready[i],final,&progress);
            if (!result.error) result.error=error;
            if (!final && error) goto done;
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
    return result;
}
