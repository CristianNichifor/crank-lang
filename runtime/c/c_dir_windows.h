/* Each native lookup takes one UTF-16 component under a retained directory
   handle. OPEN_REPARSE_POINT opens the entry itself. Reject reparse points
   before using an entry as a directory or a data file. */
#include <winternl.h>

typedef NTSTATUS (NTAPI *uni_dir_nt_create)(PHANDLE, ACCESS_MASK, POBJECT_ATTRIBUTES,
    PIO_STATUS_BLOCK, PLARGE_INTEGER, ULONG, ULONG, ULONG, ULONG, PVOID, ULONG);
typedef NTSTATUS (NTAPI *uni_dir_nt_set)(HANDLE, PIO_STATUS_BLOCK, PVOID, ULONG, FILE_INFORMATION_CLASS);
typedef ULONG (NTAPI *uni_dir_nt_error)(NTSTATUS);

#define UNI_DIR_NAME 1024
#define UNI_DIR_READ (FILE_LIST_DIRECTORY|FILE_TRAVERSE|FILE_READ_ATTRIBUTES|SYNCHRONIZE)
#define UNI_DIR_SHARE (FILE_SHARE_READ|FILE_SHARE_WRITE)
#define UNI_DIR_SHARE_ALL (UNI_DIR_SHARE|FILE_SHARE_DELETE)
#define UNI_DIR_NO_REPARSE 0x00200000UL /* FILE_OPEN_REPARSE_POINT */

static FARPROC uni_dir_proc(const char *name) {
    return GetProcAddress(GetModuleHandleW(L"ntdll.dll"),name);
}

static int uni_dir_error(NTSTATUS status) {
    if ((ULONG)status==0xc00000baUL) return UNI_FILE_DIRECTORY; /* STATUS_FILE_IS_A_DIRECTORY */
    if ((ULONG)status==0xc000050bUL) return UNI_FILE_LINK; /* STATUS_REPARSE_POINT_ENCOUNTERED */
    uni_dir_nt_error translate=(uni_dir_nt_error)uni_dir_proc("RtlNtStatusToDosError");
    return translate ? uni_win_file_failure(translate(status)) : UNI_FILE_FAILED;
}

static int uni_dir_open_name(HANDLE folder, wchar_t *name, USHORT length, ACCESS_MASK access,
                             ULONG share, ULONG disposition, ULONG options, HANDLE *opened) {
    uni_dir_nt_create create=(uni_dir_nt_create)uni_dir_proc("NtCreateFile");
    if (!create) return UNI_FILE_UNAVAILABLE;
    UNICODE_STRING text={length,length,name};
    OBJECT_ATTRIBUTES object={0};
    object.Length=sizeof(object);
    object.RootDirectory=folder;
    object.ObjectName=&text;
    object.Attributes=0x1040; /* OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE */
    IO_STATUS_BLOCK result;
    NTSTATUS status=create(opened,access|SYNCHRONIZE,&object,&result,NULL,FILE_ATTRIBUTE_NORMAL,
                           share,disposition,options|0x20,NULL,0); /* FILE_SYNCHRONOUS_IO_NONALERT */
    /* A pending deletion or a sharing conflict still occupies the name.
       Preserve actual ACL denials and the status of nonexclusive opens. */
    if (disposition==FILE_CREATE &&
        ((ULONG)status==0xc0000056UL || (ULONG)status==0xc0000043UL)) /* DELETE_PENDING, SHARING_VIOLATION */
        return UNI_FILE_EXISTS;
    return status<0 ? uni_dir_error(status) : 0;
}

/* An empty name opens the directory itself through its retained handle.
   Enumeration gets a separate file object and its own query position. */
static int uni_dir_reopen(int dir, HANDLE *opened) {
    wchar_t empty=0;
    return uni_dir_open_name((HANDLE)_get_osfhandle(dir),&empty,0,UNI_DIR_READ,
                             UNI_DIR_SHARE,FILE_OPEN,FILE_DIRECTORY_FILE|UNI_DIR_NO_REPARSE,opened);
}

static int uni_dir_attributes(HANDLE opened, DWORD *attrs) {
    FILE_ATTRIBUTE_TAG_INFO info;
    if (!GetFileInformationByHandleEx(opened,FileAttributeTagInfo,&info,sizeof(info)))
        return uni_win_file_failure(GetLastError());
    *attrs=info.FileAttributes;
    return 0;
}

static int uni_dir_check(HANDLE opened, int directory) {
    DWORD attrs;
    int status=uni_dir_attributes(opened,&attrs);
    if (status) return status;
    if (attrs&FILE_ATTRIBUTE_REPARSE_POINT) return UNI_FILE_LINK;
    if (attrs&FILE_ATTRIBUTE_DIRECTORY) return directory ? 0 : UNI_FILE_DIRECTORY;
    if (directory) return UNI_FILE_NOT_DIRECTORY;
    return GetFileType(opened)==FILE_TYPE_DISK ? 0 : UNI_FILE_NOT_REGULAR;
}

static HANDLE uni_dir_cwd(void) {
    return CreateFileW(L".",UNI_DIR_READ,UNI_DIR_SHARE,NULL,OPEN_EXISTING,
                       FILE_FLAG_BACKUP_SEMANTICS,NULL);
}

/* Folder owns the working-directory handle or the final intermediate handle.
   When starting from a descriptor, its owner keeps it alive throughout. */
typedef struct {
    HANDLE handle;
    int owned;
    wchar_t name[UNI_DIR_NAME];
    USHORT length;
} uni_dir_folder;

static void uni_dir_leave(uni_dir_folder *folder) {
    if (folder->owned) CloseHandle(folder->handle);
}

static int uni_dir_walk(int dir, const uni_u8 *path, uni_u32 length, uni_dir_folder *folder) {
    folder->owned=dir<0;
    folder->handle=dir<0 ? uni_dir_cwd() : (HANDLE)_get_osfhandle(dir);
    if (folder->handle==INVALID_HANDLE_VALUE || folder->handle==NULL) return UNI_FILE_FAILED;
    uni_u32 start=0;
    for (;;) {
        uni_u32 end=start;
        while (end<length && path[end]!='/' && path[end]>=32 && path[end]!='\\' && path[end]!=':')
            ++end;
        int count=0;
        if (end>start && end-start<UNI_DIR_NAME && (end==length || path[end]=='/'))
            count=MultiByteToWideChar(CP_UTF8,MB_ERR_INVALID_CHARS,(const char *)path+start,
                                      (int)(end-start),folder->name,UNI_DIR_NAME);
        if (!count || folder->name[count-1]==L'.' || folder->name[count-1]==L' ') {
            uni_dir_leave(folder);
            return UNI_FILE_INVALID_PATH;
        }
        folder->length=(USHORT)(count*sizeof(wchar_t));
        if (end==length) return 0;

        HANDLE child=INVALID_HANDLE_VALUE;
        int status=uni_dir_open_name(folder->handle,folder->name,folder->length,UNI_DIR_READ,
                                     UNI_DIR_SHARE,FILE_OPEN,UNI_DIR_NO_REPARSE,&child);
        if (!status) status=uni_dir_check(child,1);
        uni_dir_leave(folder);
        if (status) {
            if (child!=INVALID_HANDLE_VALUE) CloseHandle(child);
            return status;
        }
        folder->handle=child;
        folder->owned=1;
        start=end+1;
    }
}

static int uni_host_dir_open(int dir, const uni_u8 *path, uni_u32 length, int directory) {
    if (!length && directory) {
        HANDLE opened;
        if (dir<0) {
            opened=uni_dir_cwd();
            if (opened==INVALID_HANDLE_VALUE) return uni_win_file_failure(GetLastError());
        } else {
            int status=uni_dir_reopen(dir,&opened);
            if (status) return status;
        }
        return uni_win_file_descriptor(opened,_O_RDONLY);
    }
    uni_dir_folder folder;
    int status=uni_dir_walk(dir,path,length,&folder);
    if (status) return status;
    HANDLE opened;
    status=uni_dir_open_name(folder.handle,folder.name,folder.length,directory ? UNI_DIR_READ : GENERIC_READ,
                             directory ? UNI_DIR_SHARE : UNI_DIR_SHARE_ALL,FILE_OPEN,UNI_DIR_NO_REPARSE,&opened);
    uni_dir_leave(&folder);
    if (status) return status;
    status=uni_dir_check(opened,directory);
    if (status) { CloseHandle(opened); return status; }
    return uni_win_file_descriptor(opened,_O_RDONLY);
}

static int uni_host_dir_create(int dir, const uni_u8 *path, uni_u32 length, int how) {
    uni_dir_folder folder;
    int status=uni_dir_walk(dir,path,length,&folder);
    if (status) return status;
    int exclusive=how && how!=2;
    HANDLE opened;
    ACCESS_MASK access=FILE_READ_ATTRIBUTES|(how==2 ? FILE_APPEND_DATA : GENERIC_WRITE);
    status=uni_dir_open_name(folder.handle,folder.name,folder.length,access,UNI_DIR_SHARE_ALL,
                             exclusive ? FILE_CREATE : FILE_OPEN_IF,UNI_DIR_NO_REPARSE,&opened);
    uni_dir_leave(&folder);
    if (status) return exclusive && status==UNI_FILE_LINK ? UNI_FILE_EXISTS : status;
    status=uni_dir_check(opened,0);
    if (!status && !how && !SetEndOfFile(opened)) status=uni_win_file_failure(GetLastError());
    if (status) { CloseHandle(opened); return status; }
    return uni_win_file_descriptor(opened,_O_WRONLY);
}

static int uni_host_dir_mode(int dir, const uni_u8 *path, uni_u32 length) {
    uni_dir_folder folder;
    int status=uni_dir_walk(dir,path,length,&folder);
    if (status) return status;
    HANDLE opened;
    status=uni_dir_open_name(folder.handle,folder.name,folder.length,FILE_READ_ATTRIBUTES,
                             UNI_DIR_SHARE_ALL,FILE_OPEN,UNI_DIR_NO_REPARSE,&opened);
    uni_dir_leave(&folder);
    if (status) return status;
    status=uni_dir_check(opened,0);
    DWORD attrs;
    if (!status) status=uni_dir_attributes(opened,&attrs);
    CloseHandle(opened);
    /* Windows ACLs do not map onto POSIX mode bits. Refuse replacing a
       read-only target instead of clearing its attribute or copying it late. */
    return status ? status : attrs&FILE_ATTRIBUTE_READONLY ? UNI_FILE_DENIED : 0;
}

static int uni_host_dir_change(int dir, const uni_u8 *path, uni_u32 length, int change) {
    uni_dir_folder folder;
    int status=uni_dir_walk(dir,path,length,&folder);
    if (status) return status;
    HANDLE opened;
    status=uni_dir_open_name(folder.handle,folder.name,folder.length,
                             (change ? DELETE : 0)|FILE_READ_ATTRIBUTES,
                             UNI_DIR_SHARE_ALL,change ? FILE_OPEN : FILE_CREATE,
                             change ? UNI_DIR_NO_REPARSE : FILE_DIRECTORY_FILE,&opened);
    uni_dir_leave(&folder);
    if (status) return !change && status==UNI_FILE_LINK ? UNI_FILE_EXISTS : status;
    if (change) {
        DWORD attrs;
        status=uni_dir_attributes(opened,&attrs);
        if (!status) {
            int directory=(attrs&FILE_ATTRIBUTE_DIRECTORY) && !(attrs&FILE_ATTRIBUTE_REPARSE_POINT);
            if (change==1 && directory) status=UNI_FILE_DIRECTORY;
            else if (change==2 && !directory) status=UNI_FILE_NOT_DIRECTORY;
            else {
                FILE_DISPOSITION_INFO remove_entry={TRUE};
                if (!SetFileInformationByHandle(opened,FileDispositionInfo,&remove_entry,sizeof(remove_entry)))
                    status=uni_win_file_failure(GetLastError());
            }
        }
    }
    CloseHandle(opened);
    return status;
}

/* The native FileRenameInformation class accepts an open target directory
   with a single relative name. SetFileInformationByHandle's public Win32
   contract reserves that field. */
typedef struct {
    BOOLEAN replace;
    HANDLE root;
    ULONG length;
    wchar_t name[UNI_DIR_NAME+1]; /* Include the native header's WCHAR[1]. */
} uni_dir_rename_info;

static int uni_host_dir_rename(int dir, const uni_u8 *from, uni_u32 from_length,
                               const uni_u8 *to, uni_u32 to_length) {
    uni_dir_nt_set set=(uni_dir_nt_set)uni_dir_proc("NtSetInformationFile");
    if (!set) return UNI_FILE_UNAVAILABLE;
    uni_dir_folder source, target;
    int status=uni_dir_walk(dir,from,from_length,&source);
    if (status) return status;
    status=uni_dir_walk(dir,to,to_length,&target);
    if (!status) {
        HANDLE opened;
        status=uni_dir_open_name(source.handle,source.name,source.length,DELETE,
                                 UNI_DIR_SHARE_ALL,FILE_OPEN,UNI_DIR_NO_REPARSE,&opened);
        if (!status) {
            uni_dir_rename_info rename={TRUE,target.handle,target.length,{0}};
            memcpy(rename.name,target.name,target.length);
            IO_STATUS_BLOCK result;
            /* Pass the full buffer. For a single UTF-16 unit, the name
               ends before the padded FILE_RENAME_INFORMATION size on x64. */
            NTSTATUS changed=set(opened,&result,&rename,sizeof(rename),(FILE_INFORMATION_CLASS)10);
            if (changed<0) status=uni_dir_error(changed);
            CloseHandle(opened);
        }
        uni_dir_leave(&target);
    }
    uni_dir_leave(&source);
    return status;
}

static int uni_host_dir_list(int dir, uni_u8 *out, uni_u32 capacity) {
    HANDLE opened;
    int status=uni_dir_reopen(dir,&opened);
    if (status) return status;
    union { FILE_ID_BOTH_DIR_INFO alignment; uni_u8 bytes[16384]; } data;
    FILE_INFO_BY_HANDLE_CLASS query=FileIdBothDirectoryRestartInfo;
    uni_u64 total=0;
    for (;;) {
        if (!GetFileInformationByHandleEx(opened,query,data.bytes,sizeof(data.bytes))) {
            DWORD error=GetLastError();
            if (error!=ERROR_NO_MORE_FILES && error!=ERROR_FILE_NOT_FOUND) status=uni_win_file_failure(error);
            break;
        }
        query=FileIdBothDirectoryInfo;
        DWORD offset=0;
        do {
            const FILE_ID_BOTH_DIR_INFO *entry=(const FILE_ID_BOTH_DIR_INFO *)(data.bytes+offset);
            int length=(int)(entry->FileNameLength/sizeof(wchar_t));
            const wchar_t *name=entry->FileName;
            if (!(name[0]==L'.' && (length==1 || (length==2 && name[1]==L'.')))) {
                char bytes[UNI_DIR_NAME];
                int count=WideCharToMultiByte(CP_UTF8,WC_ERR_INVALID_CHARS,name,length,bytes,sizeof(bytes),NULL,NULL);
                if (!count) { status=UNI_FILE_INVALID_PATH; break; }
                DWORD attrs=entry->FileAttributes;
                if (total<capacity) out[total]=attrs&FILE_ATTRIBUTE_REPARSE_POINT ? 'l'
                    : attrs&FILE_ATTRIBUTE_DIRECTORY ? 'd' : attrs&FILE_ATTRIBUTE_DEVICE ? 'o' : 'f';
                ++total;
                for (int i=0;i<count && total+(uni_u64)i<capacity;++i) out[total+i]=(uni_u8)bytes[i];
                total+=(uni_u64)count;
                if (total<capacity) out[total]=0;
                ++total;
            }
            if (!entry->NextEntryOffset) break;
            offset+=entry->NextEntryOffset;
        } while (offset<sizeof(data.bytes));
        if (status || total>0x7fffffffULL) break;
    }
    CloseHandle(opened);
    return status ? status : total>0x7fffffffULL ? UNI_FILE_FAILED : (int)total;
}
