/* Host file access, emitted only for programs that call core.fs. */
#ifdef __wasm__
#error "core.fs is not available on the Clang Wasm backend yet"
#endif
static FILE *uni_file_open(const uni_u8 *path, uni_u64 length, const char *mode) {
    char *name=malloc(length+1);
    if (!name) return 0;
    for (uni_u64 i=0;i<length;++i) { if (!path[i]) { free(name); return 0; } name[i]=(char)path[i]; }
    name[length]=0;
    FILE *file=fopen(name,mode);
    free(name);
    return file;
}
static int uni_file_input(FILE *file, uni_u8 *data, uni_u32 capacity) {
    size_t n=fread(data,1,capacity,file);
    if (ferror(file)) return -1;
    return (int)n;
}
static uni_str uni_read_open_file(FILE *file, uni_u8 **out, uni_u64 *length) {
#define UNI_FILE_READ(data, capacity) uni_file_input(file, data, capacity)
    UNI_READ_ALL_BODY(UNI_FILE_READ)
#undef UNI_FILE_READ
}
static uni_str uni_read_file(const uni_u8 *path, uni_u64 path_length, uni_u8 **out, uni_u64 *length) {
    *out=0; *length=0;
    FILE *file=uni_file_open(path,path_length,"rb");
    if (!file) return (uni_str){"file open failed",16};
    uni_str error=uni_read_open_file(file,out,length);
    fclose(file);
    return error;
}
static uni_str uni_write_file(const uni_u8 *path, uni_u64 path_length, const uni_u8 *data, uni_u64 count) {
    FILE *file=uni_file_open(path,path_length,"wb");
    if (!file) return (uni_str){"file open failed",16};
    int failed=fwrite(data,1,count,file)!=count;
    if (fclose(file)) failed=1;
    return failed ? (uni_str){"file write failed",17} : (uni_str){0};
}
