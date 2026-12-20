/* Directory handles, emitted only for programs that call core.dir. Every call
   walks the path one name at a time and follows no symbolic link, then acts on
   the last name in the open folder that holds it, so it stays beneath the
   directory it starts from. Only a regular file opens as a file; O_NONBLOCK
   keeps a FIFO from blocking before that check (HOST-ABI.md). */
#ifdef __wasm__
__attribute__((import_module("env"), import_name("dir_open")))
extern int uni_host_dir_open(int, const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("dir_list")))
extern int uni_host_dir_list(int, uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("dir_create")))
extern int uni_host_dir_create(int, const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("dir_change")))
extern int uni_host_dir_change(int, const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("dir_rename")))
extern int uni_host_dir_rename(int, const uni_u8 *, uni_u32, const uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("dir_mode")))
extern int uni_host_dir_mode(int, const uni_u8 *, uni_u32);
#elif defined(_WIN32)
#error "core:dir is not supported on Windows: it needs openat"
#else
#include <dirent.h>
#include <sys/stat.h>
static int uni_dir_made(int dir, const char *name, int flags, int mode) {
    int handle;
    do handle=openat(dir,name,O_CLOEXEC|flags,mode); while (handle<0 && errno==EINTR);
    return uni_file_above(handle);
}
static int uni_dir_at(int dir, const char *name, int flags) { return uni_dir_made(dir,name,flags,0666); }
/* dir -1 is the process's working directory. */
static int uni_dir_start(int dir) { return dir<0 ? AT_FDCWD : dir; }
static void uni_dir_leave(int dir, int folder) { if (folder!=uni_dir_start(dir)) close(folder); }
static int uni_dir_is(int folder, const char *name, mode_t type) {
    struct stat info;
    return !fstatat(folder,name,&info,AT_SYMLINK_NOFOLLOW) && (info.st_mode&S_IFMT)==type;
}
/* A link shows as ELOOP or ENOTDIR, by what it was opened as. */
static int uni_dir_failure(int folder, const char *name, int cause) {
    return cause!=EEXIST && uni_dir_is(folder,name,S_IFLNK) ? UNI_FILE_LINK : uni_file_failure(cause);
}
#define UNI_DIR_NAME 1024
/* Open every directory on the way: folder is the one that holds the last name,
   for uni_dir_leave. 0 or a status. */
static int uni_dir_walk(int dir, const uni_u8 *path, uni_u32 length, int *folder, char *name) {
    int current=uni_dir_start(dir); uni_u32 start=0;
    for (;;) {
        uni_u32 count=0; int next;
        while (start+count<length && path[start+count]!='/') {
            if (!path[start+count] || count==UNI_DIR_NAME-1) { count=0; break; }
            name[count]=(char)path[start+count]; ++count;
        }
        name[count]=0;
        if (!count || (name[0]=='.' && (count==1 || (count==2 && name[1]=='.')))) next=UNI_FILE_INVALID_PATH;
        else if (start+count>=length) { *folder=current; return 0; }
        else {
            next=uni_dir_at(current,name,O_RDONLY|O_NOFOLLOW|O_DIRECTORY);
            if (next<0) next=uni_dir_failure(current,name,errno);
        }
        uni_dir_leave(dir,current);
        if (next<0) return next;
        current=next; start+=count+1;
    }
}
/* An empty path opens the directory itself, afresh. */
static int uni_host_dir_open(int dir, const uni_u8 *path, uni_u32 length, int directory) {
    char name[UNI_DIR_NAME]; struct stat info; int folder;
    if (!length && directory) {
        int root=uni_dir_at(uni_dir_start(dir),".",O_RDONLY|O_DIRECTORY);
        return root<0 ? uni_file_failure(errno) : root;
    }
    int status=uni_dir_walk(dir,path,length,&folder,name);
    if (status) return status;
    int handle=uni_dir_at(folder,name,O_RDONLY|O_NOFOLLOW|(directory ? O_DIRECTORY : O_NONBLOCK));
    if (handle<0) status=uni_dir_failure(folder,name,errno);
    else if (!directory) {
        status=uni_file_stat(handle,&info) ? UNI_FILE_FAILED : S_ISREG(info.st_mode) ? 0 : S_ISDIR(info.st_mode) ? UNI_FILE_DIRECTORY : UNI_FILE_NOT_REGULAR;
        if (status) close(handle);
    }
    uni_dir_leave(dir,folder);
    return status ? status : handle;
}
/* how: 0 empties what is there, 1 refuses it, 2 writes at its end, and UNI_DIR_MODE plus
   permission bits refuses too and gives the new file exactly those bits. Only O_EXCL or a file that is
   open and regular: it is emptied after that check, not by O_TRUNC. */
#define UNI_DIR_MODE 512
static int uni_host_dir_create(int dir, const uni_u8 *path, uni_u32 length, int how) {
    char name[UNI_DIR_NAME]; struct stat info; int folder, status=uni_dir_walk(dir,path,length,&folder,name);
    if (status) return status;
    int handle=uni_dir_made(folder,name,O_WRONLY|O_CREAT|O_NOFOLLOW|(how==2 ? O_NONBLOCK|O_APPEND : how ? O_EXCL : O_NONBLOCK),how>=UNI_DIR_MODE ? 0600 : 0666);
    if (handle<0) status=uni_dir_failure(folder,name,errno);
    else if (!how || how==2) {
        status=uni_file_stat(handle,&info) ? UNI_FILE_FAILED : !S_ISREG(info.st_mode) ? UNI_FILE_NOT_REGULAR
            : !how && info.st_size && uni_file_truncate(handle,0) ? UNI_FILE_FAILED : 0;
        if (status) close(handle);
    } else if (how>=UNI_DIR_MODE && fchmod(handle,(mode_t)(how-UNI_DIR_MODE))) {
        status=uni_file_failure(errno);
        unlinkat(folder,name,0); close(handle);
    }
    uni_dir_leave(dir,folder);
    return status ? status : handle;
}
/* The permission bits of the regular file at path, or why there is none. */
static int uni_host_dir_mode(int dir, const uni_u8 *path, uni_u32 length) {
    char name[UNI_DIR_NAME]; struct stat info; int folder, status=uni_dir_walk(dir,path,length,&folder,name);
    if (status) return status;
    status=fstatat(folder,name,&info,AT_SYMLINK_NOFOLLOW) ? uni_file_failure(errno) : S_ISLNK(info.st_mode) ? UNI_FILE_LINK
        : S_ISDIR(info.st_mode) ? UNI_FILE_DIRECTORY : !S_ISREG(info.st_mode) ? UNI_FILE_NOT_REGULAR : (int)(info.st_mode&0777);
    uni_dir_leave(dir,folder);
    return status;
}
/* change: 0 makes a directory, 1 deletes a file, 2 an empty directory. Like a
   rename, it acts on the name, so a link in the last place is never followed. */
static int uni_host_dir_change(int dir, const uni_u8 *path, uni_u32 length, int change) {
    char name[UNI_DIR_NAME]; int folder, status=uni_dir_walk(dir,path,length,&folder,name);
    if (status) return status;
    if (change ? unlinkat(folder,name,change==2 ? AT_REMOVEDIR : 0) : mkdirat(folder,name,0777)) {
        int cause=errno;
        /* POSIX lets unlink answer EPERM for a directory and rmdir EEXIST for a full one. */
        status=change==1 && cause==EPERM && uni_dir_is(folder,name,S_IFDIR) ? UNI_FILE_DIRECTORY
            : change==2 && cause==EEXIST ? UNI_FILE_NOT_EMPTY : uni_file_failure(cause);
    }
    uni_dir_leave(dir,folder);
    return status;
}
static int uni_host_dir_rename(int dir, const uni_u8 *from, uni_u32 from_length, const uni_u8 *to, uni_u32 to_length) {
    char old[UNI_DIR_NAME], new_name[UNI_DIR_NAME]; int source, target, status=uni_dir_walk(dir,from,from_length,&source,old);
    if (status) return status;
    status=uni_dir_walk(dir,to,to_length,&target,new_name);
    if (!status) {
        if (renameat(source,old,target,new_name)) status=errno==EEXIST ? UNI_FILE_NOT_EMPTY : uni_file_failure(errno);
        uni_dir_leave(dir,target);
    }
    uni_dir_leave(dir,source);
    return status;
}
static uni_u8 uni_dir_kind(DIR *stream, const struct dirent *entry) {
    struct stat info;
#ifdef DT_UNKNOWN
    if (entry->d_type==DT_REG) return 'f';
    if (entry->d_type==DT_DIR) return 'd';
    if (entry->d_type==DT_LNK) return 'l';
    if (entry->d_type!=DT_UNKNOWN) return 'o';
#endif
    if (fstatat(dirfd(stream),entry->d_name,&info,AT_SYMLINK_NOFOLLOW)) return 'o';
    return S_ISREG(info.st_mode) ? 'f' : S_ISDIR(info.st_mode) ? 'd' : S_ISLNK(info.st_mode) ? 'l' : 'o';
}
/* A fresh open of "." gives each listing its own read position. */
static int uni_host_dir_list(int dir, uni_u8 *out, uni_u32 capacity) {
    int handle=uni_dir_at(dir,".",O_RDONLY|O_DIRECTORY); uni_u64 total=0;
    DIR *stream=handle<0 ? 0 : fdopendir(handle);
    if (!stream) { if (handle>=0) close(handle); return -1; }
    for (;;) {
        errno=0;
        const struct dirent *entry=readdir(stream);
        if (!entry) break;
        const char *name=entry->d_name;
        if (name[0]=='.' && (!name[1] || (name[1]=='.' && !name[2]))) continue;
        if (total<capacity) out[total]=uni_dir_kind(stream,entry);
        ++total;
        do { if (total<capacity) out[total]=(uni_u8)*name; ++total; } while (*name++);
    }
    int failed=errno;
    closedir(stream);
    return failed || total>0x7fffffffULL ? -1 : (int)total;
}
#endif
static int uni_dir_open(uni_i32 dir, const uni_u8 *path, uni_u64 length, int directory) {
    return length>0xffffffffULL ? UNI_FILE_INVALID_PATH : uni_host_dir_open(dir,path,(uni_u32)length,directory);
}
static int uni_dir_create(uni_i32 dir, const uni_u8 *path, uni_u64 length, int how) {
    return length>0xffffffffULL ? UNI_FILE_INVALID_PATH : uni_host_dir_create(dir,path,(uni_u32)length,how);
}
static int uni_dir_change(uni_i32 dir, const uni_u8 *path, uni_u64 length, int change) {
    return length>0xffffffffULL ? UNI_FILE_INVALID_PATH : uni_host_dir_change(dir,path,(uni_u32)length,change);
}
static int uni_dir_mode(uni_i32 dir, const uni_u8 *path, uni_u64 length) {
    return length>0xffffffffULL ? UNI_FILE_INVALID_PATH : uni_host_dir_mode(dir,path,(uni_u32)length);
}
static int uni_dir_rename(uni_i32 dir, const uni_u8 *from, uni_u64 from_length, const uni_u8 *to, uni_u64 to_length) {
    if (from_length>0xffffffffULL || to_length>0xffffffffULL) return UNI_FILE_INVALID_PATH;
    return uni_host_dir_rename(dir,from,(uni_u32)from_length,to,(uni_u32)to_length);
}
/* The full listing length; at most capacity bytes are copied. */
static int uni_dir_list(uni_i32 dir, uni_u8 *out, uni_u64 capacity) {
    return uni_host_dir_list(dir,out,capacity>0x7fffffffULL ? 0x7fffffffu : (uni_u32)capacity);
}
