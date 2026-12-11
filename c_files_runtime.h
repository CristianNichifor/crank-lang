/* Host file access, emitted only for programs that call core.fs. */
#ifdef __wasm__
__attribute__((import_module("env"), import_name("file_open")))
extern int uni_host_file_open(const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("file_read")))
extern int uni_host_file_read(int, uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_write")))
extern int uni_host_file_write(int, const uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_close")))
extern int uni_host_file_close(int);
typedef int uni_file;
/* Status -2 from file_open: the host supplies no file system (HOST-ABI.md). */
static uni_str uni_file_open(const uni_u8 *path, uni_u64 length, int write, uni_file *file) {
    if (length>0xffffffffULL) return (uni_str){"file open failed",16};
    *file=uni_host_file_open(path,(uni_u32)length,write);
    if (*file==-2) return (uni_str){"files are not available",23};
    return *file>=0 ? (uni_str){0} : (uni_str){"file open failed",16};
}
static int uni_file_input(uni_file file, uni_u8 *data, uni_u32 capacity) { return uni_host_file_read(file,data,capacity); }
static int uni_file_output(uni_file file, const uni_u8 *data, uni_u64 count) {
    return count>0xffffffffULL || uni_host_file_write(file,data,(uni_u32)count);
}
static int uni_file_close(uni_file file) { return uni_host_file_close(file); }
#else
typedef FILE *uni_file;
static uni_str uni_file_open(const uni_u8 *path, uni_u64 length, int write, uni_file *file) {
    const uni_str failed={"file open failed",16};
    char *name=malloc(length+1);
    if (!name) return failed;
    for (uni_u64 i=0;i<length;++i) { if (!path[i]) { free(name); return failed; } name[i]=(char)path[i]; }
    name[length]=0;
    *file=fopen(name,write ? "wb" : "rb");
    free(name);
    return *file ? (uni_str){0} : failed;
}
static int uni_file_input(uni_file file, uni_u8 *data, uni_u32 capacity) {
    size_t n=fread(data,1,capacity,file);
    if (ferror(file)) return -1;
    return (int)n;
}
static int uni_file_output(uni_file file, const uni_u8 *data, uni_u64 count) { return count && fwrite(data,1,count,file)!=count; }
static int uni_file_close(uni_file file) { return fclose(file)!=0; }
#endif
static uni_str uni_read_open_file(uni_file file, uni_u8 **out, uni_u64 *length) {
#define UNI_FILE_READ(data, capacity) uni_file_input(file, data, capacity)
    UNI_READ_ALL_BODY(UNI_FILE_READ)
#undef UNI_FILE_READ
}
static uni_str uni_read_file(const uni_u8 *path, uni_u64 path_length, uni_u8 **out, uni_u64 *length) {
    uni_file file;
    *out=0; *length=0;
    uni_str error=uni_file_open(path,path_length,0,&file);
    if (error.data) return error;
    error=uni_read_open_file(file,out,length);
    uni_file_close(file);
    return error;
}
#ifdef UNI_READ_ARENA_BODY
static uni_str uni_read_open_file_arena(uni_file file, uni_u64 authority, uni_u8 **out, uni_u64 *length) {
#define UNI_FILE_READ(data, capacity) uni_file_input(file, data, capacity)
    UNI_READ_ARENA_BODY(UNI_FILE_READ)
#undef UNI_FILE_READ
}
static uni_str uni_read_file_from(uni_u64 authority, const uni_u8 *path, uni_u64 path_length, uni_u8 **out, uni_u64 *length) {
    uni_file file;
    *out=0; *length=0;
    uni_str error=uni_file_open(path,path_length,0,&file);
    if (error.data) return error;
    if (!authority) error=uni_read_open_file(file,out,length);
#ifdef UNI_NATIVE_AUTHORITY
    else if (UNI_NATIVE_AUTHORITY(authority))
        error=uni_read_copy_to_provider(authority,uni_read_open_file(file,out,length),out,length);
#endif
    else error=uni_read_open_file_arena(file,authority,out,length);
    uni_file_close(file);
    return error;
}
#endif
static uni_str uni_write_file(const uni_u8 *path, uni_u64 path_length, const uni_u8 *data, uni_u64 count) {
    uni_file file;
    uni_str error=uni_file_open(path,path_length,1,&file);
    if (error.data) return error;
    int failed=uni_file_output(file,data,count);
    if (uni_file_close(file)) failed=1;
    return failed ? (uni_str){"file write failed",17} : (uni_str){0};
}
