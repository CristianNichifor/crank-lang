/* Optional Node-API bridge to the native descriptor-relative operations.
   All paths are byte arrays, never decoded strings. See HOST-ABI.md. */
#define _GNU_SOURCE
#define _DARWIN_C_SOURCE
#include <node_api.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

typedef uint8_t uni_u8;
typedef uint32_t uni_u32;
typedef uint64_t uni_u64;
typedef int32_t uni_i32;
typedef int64_t uni_i64;
#define UNI_FILE_DESCRIPTORS_ONLY
#include "../c/c_files_runtime.h"
#include "../c/c_dir_runtime.h"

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

NAPI_MODULE_INIT() {
    static enum operation ops[]={OPEN, CREATE, MODE, CHANGE, RENAME, LIST};
    static const char *names[]={"open", "create", "mode", "change", "rename", "list"};
    for (size_t i=0;i<sizeof(ops)/sizeof(ops[0]);++i) {
        napi_value fn;
        if (napi_create_function(env,names[i],NAPI_AUTO_LENGTH,invoke,&ops[i],&fn)!=napi_ok ||
            napi_set_named_property(env,exports,names[i],fn)!=napi_ok) return NULL;
    }
    return exports;
}
