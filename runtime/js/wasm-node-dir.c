/* Optional Node-API bridge to the native descriptor-relative operations.
   All paths are byte arrays, never decoded strings. See HOST-ABI.md. */
#define _GNU_SOURCE
#define _DARWIN_C_SOURCE
#include <node_api.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#ifdef _WIN32
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0602
#endif
#include <windows.h>
#include <string.h>
#define UNI_FILE_AT
#endif

typedef uint8_t uni_u8;
typedef uint32_t uni_u32;
typedef uint64_t uni_u64;
typedef int32_t uni_i32;
typedef int64_t uni_i64;
#define UNI_FILE_DESCRIPTORS_ONLY
#ifdef _WIN32
#include "../c/c_file_time_runtime.h"
#endif
#include "../c/c_files_runtime.h"
#include "../c/c_dir_runtime.h"
#ifdef _WIN32
#define UNI_DIR_MODE 512
#endif

static int number(napi_env env, napi_value value, int32_t *out) {
    double n;
    if (napi_get_value_double(env,value,&n)!=napi_ok || !(n>=INT32_MIN && n<=INT32_MAX)) return 0;
    *out=(int32_t)n;
    return n==*out;
}

static int bytes(napi_env env, napi_value value, uni_u8 **data, size_t *length) {
    napi_typedarray_type type;
    void *start;
    if (napi_get_typedarray_info(env,value,&type,length,&start,NULL,NULL)!=napi_ok ||
        type!=napi_uint8_array || *length>INT32_MAX || (*length && !start)) return 0;
    *data=start;
    return 1;
}

enum operation { OPEN, CREATE, MODE, CHANGE, RENAME, LIST };

static napi_value invoke(napi_env env, napi_callback_info info) {
    napi_value args[3], result;
    size_t count=3, length, to_length;
    void *method;
    uni_u8 *path, *to;
    int32_t dir, option;
    int status=UNI_FILE_FAILED;
    if (napi_get_cb_info(env,info,&count,args,NULL,&method)!=napi_ok || count<2 ||
        !number(env,args[0],&dir) || dir < -1 || !bytes(env,args[1],&path,&length)) goto done;
    enum operation op=*(enum operation *)method;
    /* Only -1 is the ABI working-directory grant. In particular, never
       accept the native AT_FDCWD value from the caller. */
    if (op==LIST) {
        if (dir>=0) status=uni_dir_list(dir,path,length);
    } else if (op==MODE) {
        status=uni_dir_mode(dir,path,length);
    } else if (count==3 && op==RENAME) {
        if (bytes(env,args[2],&to,&to_length)) status=uni_dir_rename(dir,path,length,to,to_length);
    } else if (count==3 && number(env,args[2],&option)) {
        if (op==OPEN && (option==0 || option==1))
            status=uni_dir_open(dir,path,length,option);
        if (op==CREATE && ((option>=0 && option<=2) || (option>=UNI_DIR_MODE && option<=UNI_DIR_MODE+0777)))
            status=uni_dir_create(dir,path,length,option);
        if (op==CHANGE && option>=0 && option<=2)
            status=uni_dir_change(dir,path,length,option);
    }
done:
    if (napi_create_int32(env,status,&result)!=napi_ok) return NULL;
    return result;
}

#ifdef _WIN32
/* Node and the addon need not share a CRT descriptor table. Keep every
   operation on the descriptors made by the native directory runtime here. */
enum file_operation { PATH_OPEN, READ, READ_AT, WRITE, CLOSE, SYNC, MODIFIED_NS, FILE_SIZE, KIND, TRUNCATE, IDENTITY };

static HANDLE file_handle(int file) {
#ifdef _MSC_VER
    _invalid_parameter_handler previous=_set_thread_local_invalid_parameter_handler(uni_kind_invalid_parameter);
#endif
    intptr_t raw=_get_osfhandle(file);
#ifdef _MSC_VER
    _set_thread_local_invalid_parameter_handler(previous);
#endif
    return raw==-2 ? INVALID_HANDLE_VALUE : (HANDLE)raw;
}

static napi_value identity(napi_env env, HANDLE handle) {
    napi_value value;
    BY_HANDLE_FILE_INFORMATION legacy;
    FILE_ID_INFO full;
    if (GetFileType(handle)!=FILE_TYPE_DISK ||
        !GetFileInformationByHandle(handle,&legacy) ||
        !GetFileInformationByHandleEx(handle,FileIdInfo,&full,sizeof(full)) ||
        !full.VolumeSerialNumber) {
        return napi_get_null(env,&value)==napi_ok ? value : NULL;
    }
    const uni_u64 index=(uni_u64)legacy.nFileIndexHigh<<32 | legacy.nFileIndexLow;
    int nonzero=0;
    for (size_t i=0;i<sizeof(full.FileId.Identifier);++i)
        nonzero |= full.FileId.Identifier[i];
    if (!index || !nonzero) return napi_get_null(env,&value)==napi_ok ? value : NULL;
    /* The first two fields match libuv's Windows stat representation.
       The complete identity participates in native group and preopen checks. */
    char text[96];
    int length=snprintf(text,sizeof(text),"%lu:%llu:%016llx:",
        (unsigned long)legacy.dwVolumeSerialNumber,(unsigned long long)index,
        (unsigned long long)full.VolumeSerialNumber);
    if (length<0 || (size_t)length+sizeof(full.FileId.Identifier)*2>=sizeof(text)) return NULL;
    static const char hex[]="0123456789abcdef";
    for (size_t i=0;i<sizeof(full.FileId.Identifier);++i) {
        unsigned byte=full.FileId.Identifier[i];
        text[length++]=hex[byte>>4];
        text[length++]=hex[byte&15];
    }
    return napi_create_string_utf8(env,text,(size_t)length,&value)==napi_ok ? value : NULL;
}

static napi_value invoke_file(napi_env env, napi_callback_info info) {
    napi_value args[3], result;
    size_t count=3, length;
    void *method;
    uni_u8 *data;
    int32_t file, option;
    uni_u64 offset;
    bool exact;
    int64_t status=UNI_FILE_FAILED;
    if (napi_get_cb_info(env,info,&count,args,NULL,&method)!=napi_ok || !count) goto done;
    enum file_operation op=*(enum file_operation *)method;
    if (op==PATH_OPEN) {
        if (count==2 && bytes(env,args[0],&data,&length) &&
            number(env,args[1],&option) && (option==0 || option==1)) {
            status=uni_path_open(data,length,option);
            if (status>=0) {
                int checked=uni_dir_check(file_handle((int)status),option);
                if (checked) { uni_file_close((int)status); status=checked; }
            }
        }
        goto done;
    }
    if (!number(env,args[0],&file) || file<0) goto done;
    HANDLE handle=file_handle(file);
    if (handle==INVALID_HANDLE_VALUE) goto done;
    switch (op) {
        case READ: case READ_AT: case WRITE:
            if (count<2 || !bytes(env,args[1],&data,&length)) break;
            if (op==READ) status=length ? uni_file_input(file,data,(uni_u32)length) : 0;
            if (op==WRITE) status=uni_file_output(file,data,length) ? UNI_FILE_FAILED : 0;
            if (op==READ_AT && count==3 &&
                napi_get_value_bigint_uint64(env,args[2],&offset,&exact)==napi_ok && exact)
                status=uni_file_input_at(file,data,(uni_u32)length,offset);
            break;
        case CLOSE: status=uni_file_close(file) ? UNI_FILE_FAILED : 0; break;
        case SYNC: {
            DWORD attributes;
            status=uni_dir_attributes(handle,&attributes);
            if (!status) status=attributes&FILE_ATTRIBUTE_DIRECTORY ? UNI_FILE_NO_SYNC : uni_file_sync(file);
            break;
        }
        case MODIFIED_NS: {
            int64_t nanos;
            status=uni_file_modified_ns(file,&nanos);
            if (status) break;
            return napi_create_bigint_int64(env,nanos,&result)==napi_ok ? result : NULL;
        }
        case FILE_SIZE:
            return napi_create_bigint_int64(env,uni_file_size(file),&result)==napi_ok ? result : NULL;
        case KIND: status=uni_file_kind(file); break;
        case TRUNCATE:
            if (count==2 && napi_get_value_bigint_uint64(env,args[1],&offset,&exact)==napi_ok && exact)
                status=uni_file_truncate(file,offset);
            break;
        case IDENTITY: return identity(env,handle);
        default: break;
    }
done:
    return napi_create_int32(env,(int32_t)status,&result)==napi_ok ? result : NULL;
}
#endif

NAPI_MODULE_INIT() {
    static enum operation ops[]={OPEN, CREATE, MODE, CHANGE, RENAME, LIST};
    static const char *names[]={"open", "create", "mode", "change", "rename", "list"};
    for (size_t i=0;i<sizeof(ops)/sizeof(ops[0]);++i) {
        napi_value fn;
        if (napi_create_function(env,names[i],NAPI_AUTO_LENGTH,invoke,&ops[i],&fn)!=napi_ok ||
            napi_set_named_property(env,exports,names[i],fn)!=napi_ok) return NULL;
    }
#ifdef _WIN32
    static enum file_operation fops[]={PATH_OPEN, READ, READ_AT, WRITE, CLOSE, SYNC, MODIFIED_NS, FILE_SIZE, KIND, TRUNCATE, IDENTITY};
    static const char *files[]={"openPath", "read", "readAt", "write", "close", "sync", "modifiedNs", "size", "kind", "truncate", "identity"};
    for (size_t i=0;i<sizeof(fops)/sizeof(fops[0]);++i) {
        napi_value fn;
        if (napi_create_function(env,files[i],NAPI_AUTO_LENGTH,invoke_file,&fops[i],&fn)!=napi_ok ||
            napi_set_named_property(env,exports,files[i],fn)!=napi_ok) return NULL;
    }
#endif
    return exports;
}
