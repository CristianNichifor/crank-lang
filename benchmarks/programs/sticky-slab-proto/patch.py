"""Hand-edit of the emitted C for binary-trees/main_slab.uni to the sticky form.

Prototype evidence for docs/STICKY-ALLOC-DESIGN.md; not a compiler change.
    python3 uni.py build benchmarks/programs/binary-trees/main_slab.uni --release \
        --target native --native-artifact exe -o OUT/base
    python3 patch.py OUT      # writes OUT/{base,s1,s2,base_short,s1_short}.c
    clang -std=c11 -O3 -g -ffp-contract=off -fno-fast-math -Wall -Werror -Wno-unused-variable -Wno-unused-function -fPIC OUT/V.c -lm -o OUT/V.bin
s1: sticky slab_push (capacity compare, cold flag set in the slab header,
    sentinel id = the scratch element at index capacity, build returns Id,
    one verify after build). s2: s1 without the capacity compare (unsafe,
    reference only). *_short: tree_check capacity one short (failure path).
"""
import sys,re
W=sys.argv[1]
c=open(W+'/base/module.c').read()
a=c.index('static inline UNI_IRES(uni_type_3) u_function_0(uni_type_0 *arg_nodes, uni_i32 arg_depth)\n{')
b=c.index('static inline uni_i64 u_function_1(uni_type_0 *arg_nodes, uni_u32 arg_id)\n{')
PUSH='''    if (__builtin_expect(arg_nodes->len == arg_nodes->capacity, 0)) {
        u_id = uni_sticky_fail(arg_nodes);
    } else {
        arg_nodes->data[arg_nodes->len] = (uni_type_1){.f_left={.payload.v_2=4294967295u}, .f_right={.payload.v_2=4294967295u}};
        u_id = (uni_u32)arg_nodes->len;
        ++arg_nodes->len;
    }
'''
NOCAP='''    arg_nodes->data[arg_nodes->len] = (uni_type_1){.f_left={.payload.v_2=4294967295u}, .f_right={.payload.v_2=4294967295u}};
    u_id = (uni_u32)arg_nodes->len;
    ++arg_nodes->len;
'''
def mk(push):
    return '''static __attribute__((cold, noinline)) uni_u32 uni_sticky_fail(uni_type_0 *s) { s->failed = 1; return (uni_u32)s->capacity; }
static inline uni_u32 u_build_sticky(uni_type_0 *arg_nodes, uni_i32 arg_depth)
{
    uni_u32 u_id;
''' + push + '''    if (arg_depth > (uni_i32)0)
    {
        uni_u32 u_left_19 = u_build_sticky(arg_nodes, uni_checked_i32_sub(arg_depth, 1));
        uni_u32 u_right_27 = u_build_sticky(arg_nodes, uni_checked_i32_sub(arg_depth, 1));
        arg_nodes->data[(uni_u64)u_id].f_left = (uni_type_2){.payload.v_2=u_left_19};
        arg_nodes->data[(uni_u64)u_id].f_right = (uni_type_2){.payload.v_2=u_right_27};
    }
    return u_id;
}
static inline UNI_IRES(uni_type_3) u_function_0(uni_type_0 *arg_nodes, uni_i32 arg_depth)
{
    uni_u32 u_root = u_build_sticky(arg_nodes, arg_depth);
    if (arg_nodes->failed) {
        uni_type_3 u_e = (uni_type_3){.failed=1, .error=(uni_str){"slab full", 9ULL}};
        return UNI_IPACK(uni_type_3, u_e);
    }
    uni_type_3 u_ok = (uni_type_3){.failed=0, .value=u_root};
    return UNI_IPACK(uni_type_3, u_ok);
}
'''
def sticky(push):
    s=c[:a]+mk(push)+c[b:]
    td='typedef struct { uni_type_1 *data; uni_u64 len; uni_u64 capacity; } uni_type_0;'
    assert td in s
    s=s.replace(td,'typedef struct { uni_type_1 *data; uni_u64 len; uni_u64 capacity; uni_u64 failed; } uni_type_0;')
    s,n=re.subn(r'_Static_assert\([^\n]*uni_type_(0|8)\b[^\n]*\n','',s)
    al='uni_allocate(u_v_9 * sizeof(uni_type_1))'
    k=s.count('* sizeof(uni_type_1))')
    s2,m=re.subn(r'uni_allocate\((u_v_\d+) \* sizeof\(uni_type_1\)\)',r'uni_allocate((\1 + 1) * sizeof(uni_type_1))',s)
    print('asserts removed',n,'alloc sites',m,'of',k,file=sys.stderr)
    assert m>=2
    return s2
def short(s):
    # failure path: tree_check's slab gets capacity one short
    t='u_v_10.value.capacity = u_v_9;'
    assert s.count(t)==1
    return s.replace(t,'u_v_10.value.capacity = u_v_9 - 1;')
s1=sticky(PUSH); s2=sticky(NOCAP)
open(W+'/s1.c','w').write(s1); open(W+'/s2.c','w').write(s2)
open(W+'/base_short.c','w').write(short(c)); open(W+'/s1_short.c','w').write(short(s1))
open(W+'/base.c','w').write(c)
