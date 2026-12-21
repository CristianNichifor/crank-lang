/* Private launcher pipe carries one WSADuplicateSocketW record per admitted
   socket. All waits use bounded stack storage and retire callbacks before
   returning. Readiness callbacks never touch a guest buffer. */
#include <winsock2.h>
#pragma comment(lib, "ws2_32.lib")

typedef struct {
    SOCKET socket;
    WSAEVENT event;
    unsigned claimed;
} uni_win_grant;

UNI_RUNTIME_STORAGE uni_win_grant uni_win_grants[UNI_NET_WIN_COUNT] UNI_RUNTIME_INIT(= {0});
UNI_RUNTIME_STORAGE INIT_ONCE uni_win_grants_once UNI_RUNTIME_INIT(= INIT_ONCE_STATIC_INIT);

static int uni_win_release_grant(uni_win_grant *grant) {
    WSAEventSelect(grant->socket,NULL,0);
    int status=closesocket(grant->socket);
    grant->socket=INVALID_SOCKET;
    if (!WSACloseEvent(grant->event)) return -1;
    return status;
}

static void uni_win_close_grants(void) {
    for (unsigned slot=0;slot<UNI_NET_WIN_COUNT;++slot)
        if (uni_win_grants[slot].socket!=INVALID_SOCKET) uni_win_release_grant(&uni_win_grants[slot]);
    WSACleanup();
}


static BOOL CALLBACK uni_win_load_grants(PINIT_ONCE once, PVOID parameter, PVOID *context) {
    (void)once; (void)parameter;
    *context=NULL;
    HANDLE pipe=(HANDLE)(uintptr_t)UNI_NET_WIN_CONFIG;
    WSADATA startup;
    unsigned count=0;
    int started=WSAStartup(MAKEWORD(2,2),&startup)==0;
    while (started && count<UNI_NET_WIN_COUNT) {
        WSAPROTOCOL_INFOW info;
        unsigned char *data=(unsigned char *)&info;
        DWORD total=0;
        while (total<sizeof info) {
            DWORD n;
            if (!ReadFile(pipe,data+total,(DWORD)sizeof info-total,&n,NULL) || !n) break;
            total+=n;
        }
        if (total!=sizeof info || info.iSocketType!=SOCK_STREAM || info.iProtocol!=IPPROTO_TCP) break;
        SOCKET socket=WSASocketW(FROM_PROTOCOL_INFO,FROM_PROTOCOL_INFO,FROM_PROTOCOL_INFO,&info,0,
                                 WSA_FLAG_OVERLAPPED|WSA_FLAG_NO_HANDLE_INHERIT);
        if (socket==INVALID_SOCKET) break;
        WSAEVENT event=WSACreateEvent();
        if (event==WSA_INVALID_EVENT ||
            WSAEventSelect(socket,event,FD_READ|FD_WRITE|FD_CLOSE)==SOCKET_ERROR) {
            if (event!=WSA_INVALID_EVENT) WSACloseEvent(event);
            closesocket(socket);
            break;
        }
        uni_win_grants[count++]=(uni_win_grant){socket,event,0};
    }
    CloseHandle(pipe);
    if (count==UNI_NET_WIN_COUNT && atexit(uni_win_close_grants)==0) *context=(PVOID)(uintptr_t)4;
    else {
        for (unsigned i=0;i<count;++i) uni_win_release_grant(&uni_win_grants[i]);
        if (started) WSACleanup();
    }
    return TRUE;
}

static int uni_win_grants_ready(void) {
    PVOID context=NULL;
    return InitOnceExecuteOnce(&uni_win_grants_once,uni_win_load_grants,NULL,&context) && context;
}

static int uni_win_live(int slot) {
    return slot>=0 && slot<UNI_NET_WIN_COUNT && uni_win_grants_ready() &&
        uni_win_grants[slot].claimed && uni_win_grants[slot].socket!=INVALID_SOCKET;
}

static int uni_win_grant_claim(int slot) {
    if (slot<0 || slot>=UNI_NET_WIN_COUNT || !uni_win_grants_ready() || uni_win_grants[slot].claimed)
        return -1;
    uni_win_grants[slot].claimed=1;
    return slot;
}

static int uni_win_grant_close(int slot) {
    if (!uni_win_live(slot)) return -1;
    return uni_win_release_grant(&uni_win_grants[slot]);
}

static int uni_win_grant_transfer(int slot, unsigned char *into, const unsigned char *from, uni_u64 len) {
    if (!uni_win_live(slot)) return -1;
    SOCKET socket=uni_win_grants[slot].socket;
    int count=len>65536 ? 65536 : (int)len;
    int result=into ? recv(socket,(char *)into,count,0) : send(socket,(const char *)from,count,0);
    return result==SOCKET_ERROR && WSAGetLastError()==WSAEWOULDBLOCK ? -2 : result;
}

typedef struct {
    HANDLE port;
    HANDLE wait;
    unsigned slot;
} uni_win_wait;

static VOID CALLBACK uni_win_post(PVOID pointer, BOOLEAN timeout) {
    (void)timeout;
    const uni_win_wait *wait=pointer;
    PostQueuedCompletionStatus(wait->port,0,wait->slot,NULL);
}

static int uni_win_probe(WSAPOLLFD *polls, const unsigned *slots, unsigned count, int interests) {
    int result=WSAPoll(polls,count,0);
    if (result==SOCKET_ERROR) return -1;
    int ready=0;
    for (unsigned i=0;i<count;++i) {
        int read=1<<slots[i], write=read<<8;
        short events=polls[i].revents;
        if (events&(POLLERR|POLLHUP|POLLNVAL)) ready |= interests&(read|write);
        if (events&POLLRDNORM) ready |= interests&read;
        if (events&POLLWRNORM) ready |= interests&write;
    }
    return ready;
}

static int uni_win_grant_wait(int interests, int timeout_ms) {
    WSAPOLLFD polls[8];
    unsigned slots[8], count=0;
    for (unsigned slot=0;slot<8;++slot) {
        int read=1<<slot, write=read<<8;
        if (!(interests&(read|write))) continue;
        if (!uni_win_live((int)slot)) return -1;
        slots[count]=slot;
        polls[count++]=(WSAPOLLFD){uni_win_grants[slot].socket,
            (short)(((interests&read) ? POLLRDNORM : 0)|((interests&write) ? POLLWRNORM : 0)),0};
    }
    if (!count) return 0;
    int ready=uni_win_probe(polls,slots,count,interests);
    if (ready || !timeout_ms) return ready;
    HANDLE port=CreateIoCompletionPort(INVALID_HANDLE_VALUE,NULL,0,1);
    if (!port) return -1;
    ULONGLONG deadline=GetTickCount64()+(DWORD)timeout_ms;
    uni_win_wait waits[8];
    unsigned armed=0;
    /* Clear any retained edge before arming, then probe again before sleeping.
       This covers readiness between the initial probe and the disarm. */
    while (armed<count) {
        unsigned slot=slots[armed];
        uni_win_grant *grant=&uni_win_grants[slot];
        WSANETWORKEVENTS events;
        if (WSAEnumNetworkEvents(grant->socket,grant->event,&events)==SOCKET_ERROR) break;
        uni_win_wait *wait=&waits[armed];
        *wait=(uni_win_wait){port,NULL,slot};
        if (!RegisterWaitForSingleObject(&wait->wait,grant->event,uni_win_post,wait,
                                        INFINITE,WT_EXECUTEONLYONCE)) break;
        ++armed;
    }
    if (armed!=count) ready=-1;
    else ready=uni_win_probe(polls,slots,count,interests);
    while (!ready) {
        ULONGLONG now=GetTickCount64();
        if (now>=deadline) break;
        DWORD bytes;
        ULONG_PTR slot;
        OVERLAPPED *operation;
        if (!GetQueuedCompletionStatus(port,&bytes,&slot,&operation,(DWORD)(deadline-now))) {
            if (GetLastError()!=WAIT_TIMEOUT) ready=-1;
            break;
        }
        /* An unrelated direction can signal the same socket. It is safe
           to rearm only once the earlier callback has finished. */
        for (unsigned i=0;i<armed;++i) if (waits[i].slot==slot) {
            uni_win_wait *wait=&waits[i];
            UnregisterWaitEx(wait->wait,INVALID_HANDLE_VALUE);
            wait->wait=NULL;
            uni_win_grant *grant=&uni_win_grants[slot];
            WSANETWORKEVENTS events;
            if (WSAEnumNetworkEvents(grant->socket,grant->event,&events)==SOCKET_ERROR ||
                !RegisterWaitForSingleObject(&wait->wait,grant->event,uni_win_post,wait,
                                             INFINITE,WT_EXECUTEONLYONCE)) ready=-1;
            break;
        }
        if (!ready) ready=uni_win_probe(polls,slots,count,interests);
    }
    for (unsigned i=0;i<armed;++i) if (waits[i].wait)
        UnregisterWaitEx(waits[i].wait,INVALID_HANDLE_VALUE);
    CloseHandle(port);
    return ready;
}
