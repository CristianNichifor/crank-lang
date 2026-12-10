"""Hand-edit of the emitted C for binary-trees/main.uni to the reserve-proof forms.

Prototype evidence for the sticky-versus-reserve decision; not a compiler change.
    python3 uni.py build benchmarks/programs/binary-trees/main.uni --release \
        --target native --native-artifact exe -o OUT/base
    python3 patch.py OUT      # writes OUT/base/{rebuilt,tree,pair}.c
tree: one reserve per tree proves every push (needs an interprocedural bound
      on a recursive function): push has no capacity compare, build returns Id.
pair: the rule a per-function proof can check: a parent does
      'try slab.reserve(nodes, 2)' and pushes its two children unchecked, so
      one compare per two nodes and the failure still propagates by try.
"""
import sys
W=sys.argv[1]+'/base/'
c=open(W+'module.c').read()
a=c.index('static inline UNI_IRES(uni_type_3) u_function_0(uni_type_0 *arg_nodes, uni_i32 arg_depth)\n{')
b=c.index('static inline uni_i64 u_function_1(const uni_type_0 *arg_nodes, uni_u32 arg_id)\n{')
NODE='(uni_type_1){.f_left={.payload.v_2=4294967295u}, .f_right={.payload.v_2=4294967295u}}'
TREE='''static inline uni_u32 u_build_proven(uni_type_0 *arg_nodes, uni_i32 arg_depth)
{
    uni_u32 u_id = (uni_u32)arg_nodes->len;
    arg_nodes->data[arg_nodes->len] = '''+NODE+''';
    ++arg_nodes->len;
    if (arg_depth > (uni_i32)0)
    {
        uni_u32 u_left = u_build_proven(arg_nodes, uni_checked_i32_sub(arg_depth, 1));
        uni_u32 u_right = u_build_proven(arg_nodes, uni_checked_i32_sub(arg_depth, 1));
        arg_nodes->data[(uni_u64)u_id].f_left = (uni_type_2){.payload.v_2=u_left};
        arg_nodes->data[(uni_u64)u_id].f_right = (uni_type_2){.payload.v_2=u_right};
    }
    return u_id;
}
static inline UNI_IRES(uni_type_3) u_function_0(uni_type_0 *arg_nodes, uni_i32 arg_depth)
{
    uni_u64 u_need = ((uni_u64)1 << (uni_u64)(arg_depth + 1)) - 1;
    if (arg_nodes->capacity - arg_nodes->len < u_need) {
        uni_type_3 u_e = (uni_type_3){.failed=1, .error=(uni_str){"slab full", 9ULL}};
        return UNI_IPACK(uni_type_3, u_e);
    }
    uni_type_3 u_ok = (uni_type_3){.failed=0, .value=u_build_proven(arg_nodes, arg_depth)};
    return UNI_IPACK(uni_type_3, u_ok);
}
'''
PAIR='''static inline uni_u8 u_fill(uni_type_0 *arg_nodes, uni_u32 arg_id, uni_i32 arg_depth)
{
    if (arg_depth > (uni_i32)0)
    {
        if (arg_nodes->capacity - arg_nodes->len < 2) return 1;
        uni_u32 u_left = (uni_u32)arg_nodes->len;
        arg_nodes->data[arg_nodes->len] = '''+NODE+''';
        arg_nodes->data[arg_nodes->len + 1] = '''+NODE+''';
        arg_nodes->len += 2;
        arg_nodes->data[(uni_u64)arg_id].f_left = (uni_type_2){.payload.v_2=u_left};
        arg_nodes->data[(uni_u64)arg_id].f_right = (uni_type_2){.payload.v_2=u_left + 1};
        if (u_fill(arg_nodes, u_left, uni_checked_i32_sub(arg_depth, 1))) return 1;
        if (u_fill(arg_nodes, u_left + 1, uni_checked_i32_sub(arg_depth, 1))) return 1;
    }
    return 0;
}
static inline UNI_IRES(uni_type_3) u_function_0(uni_type_0 *arg_nodes, uni_i32 arg_depth)
{
    uni_type_3 u_e = (uni_type_3){.failed=1, .error=(uni_str){"slab full", 9ULL}};
    if (arg_nodes->len == arg_nodes->capacity) return UNI_IPACK(uni_type_3, u_e);
    uni_u32 u_id = (uni_u32)arg_nodes->len;
    arg_nodes->data[arg_nodes->len] = '''+NODE+''';
    ++arg_nodes->len;
    if (u_fill(arg_nodes, u_id, arg_depth)) return UNI_IPACK(uni_type_3, u_e);
    uni_type_3 u_ok = (uni_type_3){.failed=0, .value=u_id};
    return UNI_IPACK(uni_type_3, u_ok);
}
'''
def short(s):
    t='u_v_10.value.capacity = u_v_9; }'
    assert s.count(t)==1
    return s.replace(t,'u_v_10.value.capacity = u_v_9 - 1; }')
out={'rebuilt':c,'tree':c[:a]+TREE+c[b:],'pair':c[:a]+PAIR+c[b:]}
for k,v in list(out.items()): out[k+'_short']=short(v)
for k,v in out.items(): open(W+k+'.c','w').write(v)
