/* Host-independent pipe simulation. No API in this test may block. */
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include "c_process_windows_args.h"

typedef int HANDLE, BOOL;
typedef uint16_t WCHAR;
typedef uint32_t DWORD;
typedef uint64_t ULONGLONG;
enum { FALSE, TRUE, ERROR_BROKEN_PIPE, ERROR_READ_FAULT, ERROR_INVALID_PARAMETER,
       ERROR_TIMEOUT, ERROR_CANCELLED, WAIT_OBJECT_0, WAIT_TIMEOUT=258, WAIT_FAILED=259 };
#define INFINITE UINT32_MAX
enum scenario { OK, PIPE_ONE, PIPE_TWO, SPAWN, PEEK, READ, WAIT, STATUS, TIMEOUT,
                BUSY, BROKEN, BAD_COMMAND, PRE_CANCEL, SETUP_CANCEL, INVALID_EVENT, ACTIVE_CANCEL,
                FINAL_CANCEL, FINAL_CLOSE, FINAL_PEEK, FINAL_READ, DESCENDANT, WAIT_CANCEL_ERROR };
static enum scenario mode;
static unsigned opened, live, waits, elapsed, last;
static unsigned stops, exited, reap_fault;
static DWORD pending[2], consumed[2];
static DWORD GetLastError(void) { return last; }
static ULONGLONG GetTickCount64(void) { return elapsed; }
static BOOL CloseHandle(HANDLE h) {
    assert(h>=1 && h<=5 && (live & (1u<<h)));
    if ((reap_fault==3 || (mode==FINAL_CLOSE && !exited)) && h==5) { last=456; return FALSE; }
    live &= ~(1u<<h);
    last=99;
    return TRUE;
}
static BOOL CreatePipe(HANDLE *read_end, HANDLE *write_end, void *security, DWORD size) {
    assert(opened<2 && !security && size==4096);
    if ((mode==PIPE_ONE && !opened) || (mode==PIPE_TWO && opened)) {
        *read_end=*write_end=77;
        last=123;
        return FALSE;
    }
    *read_end=1+2*opened;
    *write_end=*read_end+1;
    live|=3u<<*read_end;
    ++opened;
    return TRUE;
}
static HANDLE uni_process_windows_spawn(const WCHAR *application, WCHAR *line, const HANDLE streams[3]) {
    assert(*application=='a' && line[0]=='a' && line[2]=='"' && line[3]=='b' && line[6]=='"' && !line[7]);
    assert(streams[0]==42 && streams[1]==2 && streams[2]==4);
    if (mode==SPAWN) { last=123; return 0; }
    live|=1u<<5;
    return 5;
}
static DWORD WaitForSingleObject(HANDLE child, DWORD delay) {
    if (child==6) {
        assert(delay==0);
        if (mode==INVALID_EVENT) { last=123; return WAIT_FAILED; }
        if (mode==PRE_CANCEL || (mode==SETUP_CANCEL && opened==2)) return WAIT_OBJECT_0;
        return WAIT_TIMEOUT;
    }
    if (live==(1u<<5)) {
        assert(child==5 && delay<=20);
        if (reap_fault==1) { last=456; return WAIT_FAILED; }
        return exited ? WAIT_OBJECT_0 : WAIT_TIMEOUT;
    }
    assert(child==5 && live==((1u<<1)|(1u<<3)|(1u<<5)));
    assert(delay<=5 && ++waits<10);
    if (mode==WAIT) { last=123; return WAIT_FAILED; }
    elapsed+=delay;
    if (mode==TIMEOUT) return WAIT_TIMEOUT;
    if (mode==BUSY) {
        assert(delay==0);
        elapsed++;
        pending[0]=pending[1]=8192;
        return WAIT_TIMEOUT;
    }
    /* A child exits after two fair turns. A descendant still has both
       writers open. The final snapshot has more than one chunk. */
    if (waits==3) {
        if (mode==OK) assert(consumed[0]==8192 && consumed[1]==8192);
        return WAIT_OBJECT_0;
    }
    return WAIT_TIMEOUT;
}
static DWORD WaitForMultipleObjects(DWORD n, const HANDLE *events, BOOL all, DWORD delay) {
    assert(n==2 && !all && events[0]==5 && events[1]==6);
    if (mode==WAIT_CANCEL_ERROR) { last=123; return WAIT_FAILED; }
    if (mode==ACTIVE_CANCEL && waits==1) return WAIT_OBJECT_0+1;
    return WaitForSingleObject(events[0],delay);
}
static BOOL TerminateProcess(HANDLE child, DWORD code) {
    assert(child==5 && live==(1u<<5) && code==ERROR_CANCELLED && ++stops==1);
    if (mode==WAIT_CANCEL_ERROR || mode==BUSY) {
        exited=mode==BUSY;
        last=321;
        return FALSE;
    }
    return TRUE;
}
static BOOL GetExitCodeProcess(HANDLE child, DWORD *code) {
    assert(child==5);
    if (reap_fault==2) { last=456; return FALSE; }
    if (mode==STATUS && !exited) { last=123; return FALSE; }
    *code=0xffffffffu;
    return TRUE;
}
static BOOL PeekNamedPipe(HANDLE pipe, void *buffer, DWORD size, DWORD *read_count,
                          DWORD *available, DWORD *remaining) {
    assert((pipe==1 || pipe==3) && !buffer && !size && !read_count && !remaining);
    if (mode==PEEK || (mode==FINAL_PEEK && waits==3 && pipe==1)) { last=123; return FALSE; }
    if (mode==BROKEN) { last=ERROR_BROKEN_PIPE; return FALSE; }
    *available=mode==TIMEOUT ? 0 : pending[pipe/2];
    return TRUE;
}
static BOOL ReadFile(HANDLE pipe, uint8_t *into, DWORD size, DWORD *got, void *overlapped) {
    int index=pipe/2;
    assert(!overlapped && size && size<=4096 && size<=pending[index]);
    /* A descendant writes to stderr while the last stdout chunk drains. */
    if (mode==DESCENDANT && waits==3 && !index && pending[0]==8192) pending[1]+=17;
    if (mode==READ || (mode==FINAL_READ && waits==3 && pipe==1)) { last=123; return FALSE; }
    *got=waits==3 && size>2000 ? 2000 : size;
    for (DWORD i=0; i<*got; ++i) into[i]=index ? 'E' : 'O';
    consumed[index]+=*got;
    pending[index]-=*got;
    return TRUE;
}
#include "c_process_windows_capture.h"

int main(void) {
    static uint8_t errors[16384];
    for (mode=OK; mode<=WAIT_CANCEL_ERROR; ++mode) {
        opened=waits=elapsed=exited=stops=0;
        pending[0]=pending[1]=16384;
        consumed[0]=consumed[1]=0;
        uint8_t prefix[4]={0};
        uni_process_stream outputs[2]={{prefix,3,0,FALSE},{errors,sizeof errors,0,FALSE}};
        const uint8_t command[]="a\0b c";
        WCHAR app[]={'a',0}, words[16], line[16];
        uni_process_result result=uni_process_windows_capture(app,42,command,
            sizeof command-(mode==BAD_COMMAND),words,line,16,outputs,7,mode>=PRE_CANCEL ? 6 : 0);
        if (mode==OK || mode==BROKEN || mode==FINAL_CANCEL) {
            assert(!result.error && result.exit_code==0xffffffffu);
            if (mode==OK || mode==FINAL_CANCEL) {
                assert(!pending[0] && !pending[1]);
                assert(outputs[0].truncated && outputs[0].used==3 && !memcmp(prefix,"OOO",4));
                assert(!outputs[1].truncated && outputs[1].used==sizeof errors);
                for (size_t i=0; i<sizeof errors; ++i) assert(errors[i]=='E');
            } else assert(!outputs[0].used && !outputs[1].used);
        } else if (mode==DESCENDANT) {
            assert(!result.error && !pending[0] && pending[1]==17);
            assert(outputs[1].used==sizeof errors && !outputs[1].truncated);
        } else if (mode==FINAL_READ || mode==FINAL_PEEK) {
            assert(result.error==123 && pending[0]==8192);
            assert(!pending[1] && outputs[1].used==sizeof errors);
        } else if (mode==FINAL_CLOSE || mode==STATUS) {
            DWORD original=mode==FINAL_CLOSE ? 456 : 123;
            assert(result.error==original && result.unfinished==5 && live==(1u<<5));
            assert(!pending[0] && !pending[1]);
            exited=1;
            assert(!uni_process_windows_reap(&result,TRUE,0));
            assert(!stops && !result.unfinished && result.error==original && result.exit_code==0xffffffffu);
        } else if (mode==BAD_COMMAND) assert(result.error==ERROR_INVALID_PARAMETER && !opened);
        else if (mode==TIMEOUT || mode==BUSY) assert(result.error==ERROR_TIMEOUT && elapsed==7);
        else if (mode==PRE_CANCEL || mode==SETUP_CANCEL || mode==ACTIVE_CANCEL) {
            assert(result.error==ERROR_CANCELLED);
            if (mode==PRE_CANCEL) assert(!opened);
            if (mode==SETUP_CANCEL) assert(opened==2 && !waits);
            if (mode==ACTIVE_CANCEL) assert(consumed[0]==4096 && consumed[1]==4096);
        } else assert(result.error==123);
        if (mode==PEEK || mode==READ || mode==WAIT || mode==TIMEOUT || mode==BUSY ||
            mode==ACTIVE_CANCEL || mode==WAIT_CANCEL_ERROR) {
            assert(result.unfinished==5);
            DWORD original=result.error;
            assert(uni_process_windows_reap(&result,TRUE,INFINITE)==ERROR_INVALID_PARAMETER);
            assert(uni_process_windows_reap(&result,FALSE,10)==ERROR_TIMEOUT && !stops);
            DWORD error=uni_process_windows_reap(&result,TRUE,10);
            if (mode==BUSY) {
                /* The child exited between the poll and the stop request. */
                assert(!error && !result.unfinished);
            } else {
                if (mode==WAIT_CANCEL_ERROR) assert(error==321 && !result.termination_requested);
                else {
                    assert(error==ERROR_TIMEOUT && result.termination_requested);
                    assert(uni_process_windows_reap(&result,TRUE,20)==ERROR_TIMEOUT);
                }
                assert(result.unfinished==5 && stops==1);
                exited=1;
                /* Wait, status and close failures must leave ownership
                   intact so a retry never spawns or stops another child. */
                for (reap_fault=1; reap_fault<=3; ++reap_fault) {
                    assert(uni_process_windows_reap(&result,FALSE,20)==456);
                    assert(result.unfinished==5 && result.error==original && live==(1u<<5));
                }
                reap_fault=0;
                assert(!uni_process_windows_reap(&result,FALSE,20));
            }
            assert(result.error==original && result.exit_code==0xffffffffu);
            assert(!uni_process_windows_reap(&result,TRUE,0) && !result.unfinished);
        } else assert(!result.unfinished);
        assert(!live);
    }
}
