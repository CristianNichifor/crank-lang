/* Directory handles, emitted only for programs that call core.dir. Every open
   walks the path one name at a time and follows no symbolic link, so the
   result is beneath the directory it starts from. Only a regular file opens as
   a file; O_NONBLOCK keeps a FIFO from blocking before that check (HOST-ABI.md). */
#define UNI_DIR_UNAVAILABLE (-2)
#define UNI_DIR_LINK (-3)
#ifdef __wasm__
__attribute__((import_module("env"), import_name("dir_open")))
extern int uni_host_dir_open(int, const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("dir_list")))
extern int uni_host_dir_list(int, uni_u8 *, uni_u32);
#elif defined(_WIN32)
#error "core:dir is not supported on Windows: it needs openat"
#else
#include <dirent.h>
#include <sys/stat.h>
static int uni_dir_at(int dir, const char *name, int flags) {
    int handle;
    do handle=openat(dir,name,O_RDONLY|O_CLOEXEC|flags); while (handle<0 && errno==EINTR);
    return handle;
}
/* dir -1 is the process's working directory, with an empty path. */
static int uni_host_dir_open(int dir, const uni_u8 *path, uni_u32 length, int directory) {
    if (dir<0) return length ? -1 : uni_dir_at(AT_FDCWD,".",O_DIRECTORY);
    char name[1024]; struct stat info; int current=dir; uni_u32 start=0;
    for (;;) {
        uni_u32 count=0;
        while (start+count<length && path[start+count]!='/') {
            if (!path[start+count] || count==sizeof name-1) { count=0; break; }
            name[count]=(char)path[start+count]; ++count;
        }
        name[count]=0;
        int last=start+count>=length, next=-1;
        if (count && !(name[0]=='.' && (count==1 || (count==2 && name[1]=='.')))) {
            next=uni_dir_at(current,name,O_NOFOLLOW|(last && !directory ? O_NONBLOCK : O_DIRECTORY));
            if (next<0) next=!fstatat(current,name,&info,AT_SYMLINK_NOFOLLOW) && S_ISLNK(info.st_mode) ? UNI_DIR_LINK : -1;
            else if (last && !directory && (fstat(next,&info) || !S_ISREG(info.st_mode))) { close(next); next=-1; }
        }
        if (current!=dir) close(current);
        if (next<0 || last) return next;
        current=next; start+=count+1;
    }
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
    int handle=uni_dir_at(dir,".",O_DIRECTORY); uni_u64 total=0;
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
static uni_str uni_dir_open(uni_i32 dir, const uni_u8 *path, uni_u64 length, int directory, uni_i32 *handle) {
    *handle=length>0xffffffffULL ? -1 : uni_host_dir_open(dir,path,(uni_u32)length,directory);
    if (*handle>=0) return (uni_str){0};
    if (*handle==UNI_DIR_UNAVAILABLE) return (uni_str){"directories are not available",29};
    if (*handle==UNI_DIR_LINK) return (uni_str){"path crosses a symbolic link",28};
    return directory ? (uni_str){"directory open failed",21} : (uni_str){"file open failed",16};
}
/* The full listing length; at most capacity bytes are copied. */
static uni_str uni_dir_list(uni_i32 dir, uni_u8 *out, uni_u64 capacity, uni_u64 *length) {
    int total=uni_host_dir_list(dir,out,capacity>0x7fffffffULL ? 0x7fffffffu : (uni_u32)capacity);
    if (total<0) { *length=0; return (uni_str){"directory read failed",21}; }
    *length=(uni_u64)total;
    return (uni_str){0};
}
