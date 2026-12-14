/* core.fs and core.dir over WASI preview 1 (--wasi), in place of the env file
   imports. Every path is opened one name at a time, beneath the directory before
   it, and no link is followed, so neither ".." nor a link can leave the
   directory it starts from. The direct backend has the same code in
   wasi_files.py. */
#define UNI_WASI_CALL(name) __attribute__((import_module("wasi_snapshot_preview1"), import_name(name)))
UNI_WASI_CALL("path_open")
extern int uni_wasi_path_open(int, int, const uni_u8 *, uni_u32, int, uni_u64, uni_u64, int, int *);
UNI_WASI_CALL("path_filestat_get")
extern int uni_wasi_path_filestat_get(int, int, const uni_u8 *, uni_u32, uni_u64 *);
UNI_WASI_CALL("fd_filestat_get")
extern int uni_wasi_fd_filestat_get(int, uni_u64 *);
UNI_WASI_CALL("fd_filestat_set_size")
extern int uni_wasi_fd_filestat_set_size(int, uni_u64);
UNI_WASI_CALL("fd_prestat_get")
extern int uni_wasi_fd_prestat_get(int, uni_u32 *);
UNI_WASI_CALL("fd_prestat_dir_name")
extern int uni_wasi_fd_prestat_dir_name(int, uni_u8 *, uni_u32);
UNI_WASI_CALL("fd_readdir")
extern int uni_wasi_fd_readdir(int, uni_u8 *, uni_u32, uni_u64, uni_u32 *);
UNI_WASI_CALL("fd_close")
extern int uni_wasi_fd_close(int);
/* Each handle asks for the rights it uses. A directory gets the right to create
   below it only on the way to a file that is written, never as a DirCap. */
#define UNI_WASI_READ_RIGHTS (1ULL<<1|1ULL<<21) /* fd_read, fd_filestat_get */
#define UNI_WASI_WRITE_RIGHTS (1ULL<<6|1ULL<<21|1ULL<<22) /* fd_write, fd_filestat_get, fd_filestat_set_size */
#define UNI_WASI_CREATE_RIGHT (1ULL<<10) /* path_create_file */
#define UNI_WASI_DIRECTORY_RIGHTS (1ULL<<13|1ULL<<14|1ULL<<18|1ULL<<21) /* path_open, fd_readdir, path_filestat_get, fd_filestat_get */
/* What the last name of a path opens as; the last three are the modes of file_open. */
#define UNI_WASI_SEEK_RIGHT (1ULL<<2) /* node:wasi wants it of the directory a file is opened for writing in */
/* How often to start again when another program changes the tree in between. */
#define UNI_WASI_TRIES 16
enum { UNI_WASI_DIRECTORY, UNI_WASI_REGULAR, UNI_WASI_READ, UNI_WASI_WRITE, UNI_WASI_NEW };
static int uni_wasi_file_failure(int cause) {
    switch (cause) {
    case 44: return UNI_FILE_NOT_FOUND;                  /* noent */
    case 2: case 63: case 69: case 76: return UNI_FILE_DENIED; /* acces, perm, rofs, notcapable */
    case 20: return UNI_FILE_EXISTS;                     /* exist */
    case 31: return UNI_FILE_DIRECTORY;                  /* isdir */
    case 54: return UNI_FILE_NOT_DIRECTORY;              /* notdir */
    case 60: return UNI_FILE_NOT_REGULAR;                /* nxio */
    case 25: case 37: return UNI_FILE_INVALID_PATH;      /* ilseq, nametoolong */
    case 32: return UNI_FILE_LINK;                       /* loop */
    default: return UNI_FILE_FAILED;
    }
}
/* The filestat of a name itself, links not followed: its type, or -1. Words 0
   and 1 are the device and inode, 4 the size. */
static int uni_wasi_look(int dir, const uni_u8 *name, uni_u32 count, uni_u64 *info) {
    return uni_wasi_path_filestat_get(dir,0,name,count,info) ? -1 : (int)(info[2]&0xff);
}
/* Why a name of this type cannot open as kind, or 0. */
static int uni_wasi_refusal(int kind, int type) {
    if (type<0) return 0;
    if (kind==UNI_WASI_NEW) return UNI_FILE_EXISTS;
    if (type==7) return UNI_FILE_LINK;
    if (kind==UNI_WASI_DIRECTORY) return type==3 ? 0 : UNI_FILE_NOT_DIRECTORY;
    return type==3 ? UNI_FILE_DIRECTORY : kind==UNI_WASI_REGULAR && type!=4 ? UNI_FILE_NOT_REGULAR : 0;
}
/* Open one name beneath dir: as a directory on the way to last, or at the end
   as last itself. The look before names the cause, and keeps Wasmtime from
   waiting for the writer of a FIFO. The name can change after it, and node:wasi
   follows a link even without symlink_follow. So only excl, which follows none,
   makes a file, what opened must also be what the name itself is, and only then
   is a file truncated. */
static int uni_wasi_open_name(int dir, const uni_u8 *name, uni_u32 count, int kind, int last) {
    int directory=kind==UNI_WASI_DIRECTORY, writes=last>=UNI_WASI_WRITE; uni_u64 named[8], opened[8];
    uni_u64 access=writes ? UNI_WASI_WRITE_RIGHTS : UNI_WASI_READ_RIGHTS;
    uni_u64 below=UNI_WASI_DIRECTORY_RIGHTS|(writes ? UNI_WASI_CREATE_RIGHT : 0);
    uni_u64 inherited=directory ? below|access|(writes ? UNI_WASI_SEEK_RIGHT : 0) : 0;
    for (int tries=0;tries<UNI_WASI_TRIES;++tries) {
        int file=-1, type=uni_wasi_look(dir,name,count,named), status=uni_wasi_refusal(kind,type);
        if (status) return status;
        int make=kind==UNI_WASI_NEW || (kind==UNI_WASI_WRITE && type<0);
        int cause=uni_wasi_path_open(dir,0,name,count,directory ? 2 : make ? 1|4 : 0,directory ? below : access,inherited, /* directory; creat and excl */
            kind==UNI_WASI_REGULAR ? 4 : 0,&file);
        if (kind==UNI_WASI_WRITE && cause==(make ? 20 : 44)) continue; /* the name was made (exist) or removed (noent) since the look */
        if (cause) return uni_wasi_file_failure(cause);
        if (make) return file;
        type=uni_wasi_look(dir,name,count,named);
        status=uni_wasi_refusal(kind,type);
        if (!status && uni_wasi_fd_filestat_get(file,opened)) status=UNI_FILE_FAILED;
        if (!status && (type<0 || named[0]!=opened[0] || named[1]!=opened[1])) { uni_wasi_fd_close(file); continue; } /* the name was replaced since */
        if (!status && kind==UNI_WASI_WRITE && type==4 && opened[4] && uni_wasi_fd_filestat_set_size(file,0)) status=UNI_FILE_FAILED;
        if (!status) return file;
        uni_wasi_fd_close(file);
        return status;
    }
    return UNI_FILE_FAILED;
}
/* core.dir hands over parsed names, checked here again; a core.fs
   path is a host path, where "." and an empty name stay in place. As natively,
   no file is made from a name with a slash after it. */
static int uni_wasi_open_path(int dir, const uni_u8 *path, uni_u32 length, int kind) {
    int raw=kind>=UNI_WASI_READ, current=dir; uni_u32 start=0;
    if (raw && !length) return UNI_FILE_NOT_FOUND;
    if (raw && path[0]=='/') return UNI_FILE_DENIED;
    for (uni_u32 i=0;i<length;++i) if (!path[i]) return UNI_FILE_INVALID_PATH;
    for (;;) {
        const uni_u8 *name=path+start; uni_u32 count=0; int next;
        while (start+count<length && name[count]!='/') ++count;
        int last=start+count>=length, here=!count || (count==1 && name[0]=='.');
        uni_u32 rest=start+count;
        while (rest<length && path[rest]=='/') ++rest;
        if (here) next=!raw ? UNI_FILE_INVALID_PATH : !last ? current : kind==UNI_WASI_NEW ? UNI_FILE_EXISTS : UNI_FILE_DIRECTORY;
        else if (count==2 && name[0]=='.' && name[1]=='.') next=raw ? UNI_FILE_DENIED : UNI_FILE_INVALID_PATH;
        else if (kind>=UNI_WASI_WRITE && !last && rest==length) next=UNI_FILE_DIRECTORY;
        else next=uni_wasi_open_name(current,name,count,last ? kind : UNI_WASI_DIRECTORY,kind);
        if (current!=dir && current!=next) uni_wasi_fd_close(current);
        if (next<0 || last) return next;
        current=next; start+=count+1;
    }
}
/* The directory the embedder gave as "." or "/"; no other one stands in for it. */
static int uni_wasi_root(void) {
    for (int file=3;;++file) {
        uni_u32 given[2]; uni_u8 name=0;
        if (uni_wasi_fd_prestat_get(file,given)) return -1;
        if ((given[0]&0xff) || given[1]!=1 || uni_wasi_fd_prestat_dir_name(file,&name,1)) continue;
        if (name=='.' || name=='/') return file;
    }
}
static int uni_host_file_open(const uni_u8 *path, uni_u32 length, int mode) {
    int root=uni_wasi_root();
    return root<0 ? UNI_FILE_UNAVAILABLE : uni_wasi_open_path(root,path,length,UNI_WASI_READ+mode);
}
/* A fresh handle for the root, so that closing it leaves the embedder's open. */
static int uni_host_dir_open(int dir, const uni_u8 *path, uni_u32 length, int directory) {
    if (dir>=0) return uni_wasi_open_path(dir,path,length,directory ? UNI_WASI_DIRECTORY : UNI_WASI_REGULAR);
    if (length) return UNI_FILE_INVALID_PATH;
    int root=uni_wasi_root();
    return root<0 ? UNI_FILE_UNAVAILABLE : uni_wasi_open_name(root,(const uni_u8 *)".",1,UNI_WASI_DIRECTORY,UNI_WASI_DIRECTORY);
}
static int uni_host_file_read(int file, uni_u8 *data, uni_u32 capacity) {
    uni_wasi_iovec io={data,capacity}; uni_u32 done=0;
    return uni_wasi_fd_read(file,&io,1,&done) ? -1 : (int)done;
}
static int uni_host_file_write(int file, const uni_u8 *data, uni_u32 count) {
    while (count) {
        uni_wasi_iovec io={data,count}; uni_u32 done=0;
        if (uni_wasi_fd_write(file,&io,1,&done) || !done) return -1;
        data+=done; count-=done;
    }
    return 0;
}
static int uni_host_file_close(int file) { return uni_wasi_fd_close(file); }
/* fd_readdir fills a buffer with 24-byte records (next cookie, inode, name
   length, type), each before its name, and cuts the last one short. Wasmtime
   looks at every entry of the directory in each call, so a buffer that fills
   grows and the listing starts again: one call that holds it all. Only when
   there is no memory for that do more calls follow. The call fails with noent
   when an entry goes away before Wasmtime looks at it, which a new start mends. */
static int uni_host_dir_list(int dir, uni_u8 *out, uni_u32 capacity) {
    static uni_u32 hint; /* the size that the listing before this one needed */
    uni_u64 small[512]; uni_u32 size=sizeof small, used=0; uni_u8 *buffer=(uni_u8 *)small, *large=0;
    if (hint && (large=uni_allocate(hint))) { buffer=large; size=hint; }
    int tries=0, answer=-1;
    for (;;) {
        uni_u64 cookie=0, total=0; int cause, again=0;
        while (!(cause=uni_wasi_fd_readdir(dir,buffer,size,cookie,&used))) {
            uni_u8 *larger=used==size && !cookie ? uni_allocate((uni_u64)size*16) : 0;
            if (larger) { uni_release(large); buffer=large=larger; size*=16; again=1; break; }
            uni_u32 at=0, length;
            for (;at+24<=used;at+=24+length) {
                const uni_u8 *entry=buffer+at, *name=entry+24;
                uni_u64 next=0; for (int i=8;i--;) next=next<<8|entry[i];
                length=(uni_u32)entry[16]|(uni_u32)entry[17]<<8|(uni_u32)entry[18]<<16|(uni_u32)entry[19]<<24;
                if (length>used-at-24) break;
                cookie=next;
                if (length && name[0]=='.' && (length==1 || (length==2 && name[1]=='.'))) continue;
                if (total<capacity) out[total]=entry[20]==4 ? 'f' : entry[20]==3 ? 'd' : entry[20]==7 ? 'l' : 'o';
                ++total;
                for (uni_u32 i=0;i<length;++i,++total) if (total<capacity) out[total]=name[i];
                if (total<capacity) out[total]=0;
                ++total;
            }
            if (used<size) { answer=total>0x7fffffffULL ? -1 : (int)total; break; }
            if (!at) break; /* a name longer than the buffer */
        }
        if (!again && (cause!=44 || ++tries==UNI_WASI_TRIES)) break;
    }
    hint=used<sizeof small ? 0 : size;
    uni_release(large);
    return answer;
}
