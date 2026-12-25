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
#ifdef UNI_FILE_AT
UNI_WASI_CALL("fd_pread")
extern int uni_wasi_fd_pread(int, const uni_wasi_iovec *, int, uni_u64, uni_u32 *);
#endif
UNI_WASI_CALL("fd_close")
extern int uni_wasi_fd_close(int);
UNI_WASI_CALL("fd_sync")
extern int uni_wasi_fd_sync(int);
UNI_WASI_CALL("path_create_directory")
extern int uni_wasi_path_create_directory(int, const uni_u8 *, uni_u32);
UNI_WASI_CALL("path_unlink_file")
extern int uni_wasi_path_unlink_file(int, const uni_u8 *, uni_u32);
UNI_WASI_CALL("path_remove_directory")
extern int uni_wasi_path_remove_directory(int, const uni_u8 *, uni_u32);
UNI_WASI_CALL("path_rename")
extern int uni_wasi_path_rename(int, const uni_u8 *, uni_u32, int, const uni_u8 *, uni_u32);
/* A program asks for the rights it uses: without a call that creates, renames or
   deletes, no directory has the right to. */
#ifdef UNI_FILE_AT
#define UNI_WASI_READ_RIGHTS (1ULL<<1|1ULL<<2|1ULL<<21) /* fd_read, fd_seek (fd_pread), fd_filestat_get */
#else
#define UNI_WASI_READ_RIGHTS (1ULL<<1|1ULL<<21) /* fd_read, fd_filestat_get */
#endif
#define UNI_WASI_WRITE_RIGHTS (1ULL<<4|1ULL<<6|1ULL<<21|1ULL<<22) /* fd_sync, fd_write, fd_filestat_get, fd_filestat_set_size */
#define UNI_WASI_LOOK_RIGHTS (1ULL<<13|1ULL<<14|1ULL<<18|1ULL<<21) /* path_open, fd_readdir, path_filestat_get, fd_filestat_get */
#ifdef UNI_DIR_CHANGES
/* fd_sync, path_create_directory, path_create_file, path_rename_source and _target, path_remove_directory, path_unlink_file */
#define UNI_WASI_DIRECTORY_RIGHTS (UNI_WASI_LOOK_RIGHTS|1ULL<<4|1ULL<<9|1ULL<<10|1ULL<<16|1ULL<<17|1ULL<<25|1ULL<<26)
/* fd_seek: node:wasi wants it of the directory a file is opened for writing in */
#define UNI_WASI_INHERITED_RIGHTS (UNI_WASI_DIRECTORY_RIGHTS|UNI_WASI_READ_RIGHTS|UNI_WASI_WRITE_RIGHTS|1ULL<<2)
#else
#define UNI_WASI_DIRECTORY_RIGHTS UNI_WASI_LOOK_RIGHTS
#define UNI_WASI_INHERITED_RIGHTS (UNI_WASI_LOOK_RIGHTS|UNI_WASI_READ_RIGHTS)
#endif
/* How often to start again when another program changes the tree in between. */
#define UNI_WASI_TRIES 16
/* What the last name of a path opens as: FILE is a regular file or any other that
   is no directory, WRITE empties what is there, APPEND keeps it, PARENT leaves the name and answers the folder that holds it. */
enum { UNI_WASI_DIRECTORY, UNI_WASI_REGULAR, UNI_WASI_FILE, UNI_WASI_WRITE, UNI_WASI_APPEND, UNI_WASI_NEW, UNI_WASI_PARENT };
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
    case 55: return UNI_FILE_NOT_EMPTY;                  /* notempty */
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
    return type==3 ? UNI_FILE_DIRECTORY : kind!=UNI_WASI_FILE && type!=4 ? UNI_FILE_NOT_REGULAR : 0;
}
/* Open one name beneath dir. The look before names the cause, and keeps Wasmtime
   from waiting for the writer of a FIFO. The name can change after it, and
   node:wasi follows a link even without symlink_follow. So only excl, which
   follows none, makes a file, what opened must also be what the name itself is,
   and only then is a file truncated. */
static int uni_wasi_open_name(int dir, const uni_u8 *name, uni_u32 count, int kind) {
    int directory=kind==UNI_WASI_DIRECTORY, old=kind==UNI_WASI_WRITE || kind==UNI_WASI_APPEND; uni_u64 named[8], opened[8];
    uni_u64 rights=directory ? UNI_WASI_DIRECTORY_RIGHTS : kind>=UNI_WASI_WRITE ? UNI_WASI_WRITE_RIGHTS : UNI_WASI_READ_RIGHTS;
    for (int tries=0;tries<UNI_WASI_TRIES;++tries) {
        int file=-1, type=uni_wasi_look(dir,name,count,named), status=uni_wasi_refusal(kind,type);
        if (status) return status;
        int make=kind==UNI_WASI_NEW || (old && type<0);
        int cause=uni_wasi_path_open(dir,0,name,count,directory ? 2 : make ? 1|4 : 0,rights,directory ? UNI_WASI_INHERITED_RIGHTS : 0, /* directory; creat and excl */
            kind==UNI_WASI_REGULAR ? 4 : kind==UNI_WASI_APPEND ? 1 : 0,&file); /* nonblock, append */
        if (old && cause==(make ? 20 : 44)) continue; /* the name was made (exist) or removed (noent) since the look */
        if (cause) return uni_wasi_file_failure(cause);
        if (make) return file;
        type=uni_wasi_look(dir,name,count,named);
        status=uni_wasi_refusal(kind,type);
        if (!status && uni_wasi_fd_filestat_get(file,opened)) status=UNI_FILE_FAILED;
        if (!status && (type<0 || named[0]!=opened[0] || named[1]!=opened[1])) { uni_wasi_fd_close(file); continue; } /* the name was replaced since */
#ifdef UNI_DIR_CHANGES
        if (!status && kind==UNI_WASI_WRITE && opened[4] && uni_wasi_fd_filestat_set_size(file,0)) status=UNI_FILE_FAILED;
#endif
        if (!status) return file;
        uni_wasi_fd_close(file);
        return status;
    }
    return UNI_FILE_FAILED;
}
/* core.dir hands over parsed names, checked here again. In a path of the host
   (raw) "." and an empty name stay in place; ".." is refused, because what is
   above can be outside of what the host gave. */
static int uni_wasi_open_path(int dir, const uni_u8 *path, uni_u32 length, int kind, int raw) {
    int current=dir; uni_u32 start=0;
    for (uni_u32 i=0;i<length;++i) if (!path[i]) return UNI_FILE_INVALID_PATH;
    for (;;) {
        const uni_u8 *name=path+start; uni_u32 count=0; int next;
        while (start+count<length && name[count]!='/') ++count;
        int last=start+count>=length, here=!count || (count==1 && name[0]=='.');
        if (here) next=!raw ? UNI_FILE_INVALID_PATH : !last ? current : kind!=UNI_WASI_DIRECTORY ? UNI_FILE_DIRECTORY
            : uni_wasi_open_name(current,(const uni_u8 *)".",1,UNI_WASI_DIRECTORY);
        else if (count==2 && name[0]=='.' && name[1]=='.') next=raw ? UNI_FILE_NOT_GRANTED : UNI_FILE_INVALID_PATH;
        else if (last && kind==UNI_WASI_PARENT) next=current;
        else next=uni_wasi_open_name(current,name,count,last ? kind : UNI_WASI_DIRECTORY);
        if (current!=dir && current!=next) uni_wasi_fd_close(current);
        if (next<0 || last) return next;
        current=next; start+=count+1;
    }
}
/* The directory that dir is: -1 is the one the embedder gave as "." or "/"; no
   other one stands in for it. -1 without one. */
static int uni_wasi_root(int dir) {
    if (dir>=0) return dir;
    for (int file=3;;++file) {
        uni_u32 given[2]; uni_u8 name=0;
        if (uni_wasi_fd_prestat_get(file,given)) return -1;
        if ((given[0]&0xff) || given[1]!=1 || uni_wasi_fd_prestat_dir_name(file,&name,1)) continue;
        if (name=='.' || name=='/') return file;
    }
}
/* How many bytes of path name the directory the host gave as name, or -1 when the
   path is not in it. "./" before either counts for nothing. */
static int uni_wasi_within(const uni_u8 *path, uni_u32 length, const uni_u8 *name, uni_u32 count) {
    uni_u32 at=0, from=0;
    if ((path[0]=='/')!=(count && name[0]=='/')) return -1;
    while (at<length && path[at]=='.' && (at+1==length || path[at+1]=='/')) at+=1+(at+1<length);
    while (from<count && name[from]=='.' && (from+1==count || name[from+1]=='/')) from+=1+(from+1<count);
    while (count>from && name[count-1]=='/') --count;
    for (;from<count;++from,++at) if (at>=length || path[at]!=name[from]) return -1;
    return at && at<length && path[at-1]!='/' && path[at]!='/' ? -1 : (int)at;
}
/* The longest directory that the host gave and that holds the path. */
static int uni_host_path_open(const uni_u8 *path, uni_u32 length, int directory) {
    uni_u8 name[1024]; uni_u32 given[2]; int best=-1, used=-1;
    if (!length) return UNI_FILE_NOT_FOUND;
    for (int file=3;!uni_wasi_fd_prestat_get(file,given);++file) {
        if ((given[0]&0xff) || given[1]>sizeof name || uni_wasi_fd_prestat_dir_name(file,name,given[1])) continue;
        int within=uni_wasi_within(path,length,name,given[1]);
        if (within>used) { best=file; used=within; }
    }
    if (best<0 && path[0]!='/') { best=uni_wasi_root(-1); used=0; } /* given as "/" alone */
    if (best<0) return UNI_FILE_NOT_GRANTED;
    return uni_wasi_open_path(best,path+used,length-(uni_u32)used,directory ? UNI_WASI_DIRECTORY : UNI_WASI_FILE,1);
}
/* An empty path opens the directory itself, afresh, so that closing it leaves
   the one of the embedder open. */
static int uni_host_dir_open(int dir, const uni_u8 *path, uni_u32 length, int directory) {
    int start=uni_wasi_root(dir);
    if (start<0) return UNI_FILE_UNAVAILABLE;
    return uni_wasi_open_path(start,path,length,directory ? UNI_WASI_DIRECTORY : UNI_WASI_REGULAR,directory && !length);
}
static int uni_host_dir_create(int dir, const uni_u8 *path, uni_u32 length, int how) {
    int start=uni_wasi_root(dir);
    return start<0 ? UNI_FILE_UNAVAILABLE : uni_wasi_open_path(start,path,length,how==2 ? UNI_WASI_APPEND : how ? UNI_WASI_NEW : UNI_WASI_WRITE,0);
}
/* Where the last name of a parsed path starts. */
static uni_u32 uni_wasi_last(const uni_u8 *path, uni_u32 length) {
    while (length && path[length-1]!='/') --length;
    return length;
}
/* The status of a change that answered cause in folder. */
static int uni_wasi_changed(int cause, int start, int folder) {
    if (folder!=start) uni_wasi_fd_close(folder);
    return cause ? uni_wasi_file_failure(cause) : 0;
}
static int uni_host_dir_change(int dir, const uni_u8 *path, uni_u32 length, int change) {
    int start=uni_wasi_root(dir), folder=start<0 ? UNI_FILE_UNAVAILABLE : uni_wasi_open_path(start,path,length,UNI_WASI_PARENT,0);
    if (folder<0) return folder;
    uni_u32 last=uni_wasi_last(path,length), count=length-last; const uni_u8 *name=path+last;
    int cause=change==0 ? uni_wasi_path_create_directory(folder,name,count) : change==1
        ? uni_wasi_path_unlink_file(folder,name,count) : uni_wasi_path_remove_directory(folder,name,count);
    /* POSIX hosts can report PERM for unlink(directory). Inspect only the
       final name, without following a link, before closing its parent. */
    if (change==1 && cause==63) {
        uni_u64 info[8];
        if (uni_wasi_look(folder,name,count,info)==3) cause=31; /* isdir */
    }
    if (change==2 && cause==20) cause=55; /* exist on rmdir means notempty */
    return uni_wasi_changed(cause,start,folder);
}
/* WASI tells no permission bits and sets none, so a regular file has 0. */
static int uni_host_dir_mode(int dir, const uni_u8 *path, uni_u32 length) {
    uni_u64 info[8]; int start=uni_wasi_root(dir), folder=start<0 ? UNI_FILE_UNAVAILABLE : uni_wasi_open_path(start,path,length,UNI_WASI_PARENT,0);
    if (folder<0) return folder;
    uni_u32 last=uni_wasi_last(path,length);
    int cause=uni_wasi_path_filestat_get(folder,0,path+last,length-last,info);
    return uni_wasi_changed(cause,start,folder)|(cause ? 0 : uni_wasi_refusal(UNI_WASI_WRITE,(int)(info[2]&0xff)));
}
static int uni_host_dir_rename(int dir, const uni_u8 *from, uni_u32 from_length, const uni_u8 *to, uni_u32 to_length) {
    int start=uni_wasi_root(dir), source=start<0 ? UNI_FILE_UNAVAILABLE : uni_wasi_open_path(start,from,from_length,UNI_WASI_PARENT,0);
    if (source<0) return source;
    int target=uni_wasi_open_path(start,to,to_length,UNI_WASI_PARENT,0);
    if (target<0) { uni_wasi_changed(0,start,source); return target; }
    uni_u32 old=uni_wasi_last(from,from_length), last=uni_wasi_last(to,to_length);
    int cause=uni_wasi_path_rename(source,from+old,from_length-old,target,to+last,to_length-last);
    uni_wasi_changed(0,start,source);
    return uni_wasi_changed(cause==20 ? 55 : cause,start,target); /* exist on rename means notempty */
}
static int uni_host_file_read(int file, uni_u8 *data, uni_u32 capacity) {
    uni_wasi_iovec io={data,capacity}; uni_u32 done=0;
    return uni_wasi_fd_read(file,&io,1,&done) ? -1 : (int)done;
}
#ifdef UNI_FILE_AT
static int uni_host_file_read_at(int file, uni_u8 *data, uni_u32 capacity, uni_u64 at) {
    uni_wasi_iovec io={data,capacity}; uni_u32 done=0;
    return at>>63 || uni_wasi_fd_pread(file,&io,1,at,&done) ? -1 : (int)done;
}
#endif
static int uni_host_file_write(int file, const uni_u8 *data, uni_u32 count) {
    while (count) {
        uni_wasi_iovec io={data,count}; uni_u32 done=0;
        if (uni_wasi_fd_write(file,&io,1,&done) || !done) return -1;
        data+=done; count-=done;
    }
    return 0;
}
static int uni_host_file_close(int file) { return uni_wasi_fd_close(file); }
static int uni_host_file_modified_ns(int file, uni_u8 *out, uni_u32 capacity) {
    if (file<0 || capacity<8) return UNI_FILE_FAILED;
    uni_u64 stat[8];
    int cause=uni_wasi_fd_filestat_get(file,stat);
    if (cause==2 || cause==63 || cause==69 || cause==76) return UNI_FILE_DENIED;
    if (cause==52 || cause==58 || cause==61) return UNI_FILE_UNAVAILABLE;
    if (cause) return UNI_FILE_FAILED;
    if (((uni_u8 *)stat)[16]!=4 || stat[6]>>63) return UNI_FILE_UNAVAILABLE;
    for (int i=0;i<8;i++) out[i]=((uni_u8 *)stat)[48+i];
    return 0;
}
/* The size field of the filestat, at byte 32. */
static uni_i64 uni_host_file_size(int file) { uni_u64 stat[8]; return uni_wasi_fd_filestat_get(file,stat) ? UNI_FILE_FAILED : (uni_i64)stat[4]; }
static int uni_host_file_kind(int file) {
    if (file<0) return UNI_FILE_FAILED;
    uni_u64 stat[8];
    int cause=uni_wasi_fd_filestat_get(file,stat);
    if (cause==2 || cause==63 || cause==69 || cause==76) return UNI_FILE_DENIED;
    if (cause==52 || cause==58) return UNI_FILE_UNAVAILABLE; /* nosys, notsup */
    if (cause) return UNI_FILE_FAILED;
    uni_u8 type=((uni_u8 *)stat)[16];
    if (type==4) return 0;
    if (type>=1 && type<=7) return 1;
    return UNI_FILE_UNAVAILABLE;
}
static int uni_host_file_truncate(int file, uni_u64 size) { return size>>63 || uni_wasi_fd_filestat_set_size(file,size) ? UNI_FILE_FAILED : 0; }
/* Wasmtime syncs files but no directory: badf, for a handle that is open.
   node:wasi on Windows answers perm for one. */
static int uni_host_file_sync(int file) { int cause=uni_wasi_fd_sync(file); return cause==8 || cause==63 ? UNI_FILE_NO_SYNC : cause ? UNI_FILE_FAILED : 0; }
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
        if (cause==52 || cause==58) answer=UNI_FILE_UNAVAILABLE; /* nosys, notsup */
        if (cause==2 || cause==63 || cause==69 || cause==76) answer=UNI_FILE_DENIED;
        if (!again && (cause!=44 || ++tries==UNI_WASI_TRIES)) break;
    }
    hint=used<sizeof small ? 0 : size;
    uni_release(large);
    return answer;
}
