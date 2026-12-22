struct aligned_payload {
    unsigned char marker;
    _Alignas(8) _Alignas(1 << 5) __UINT64_TYPE__ count;
    unsigned int tail __attribute__((aligned(16)));
    _Alignas(0) unsigned char end;
};

_Static_assert(_Alignof(struct aligned_payload) == 32, "payload alignment");
_Static_assert(sizeof(struct aligned_payload) == 64, "payload size");
_Static_assert(__builtin_offsetof(struct aligned_payload, count) == 32, "count offset");
_Static_assert(__builtin_offsetof(struct aligned_payload, tail) == 48, "tail offset");
_Static_assert(__builtin_offsetof(struct aligned_payload, end) == 52, "end offset");

struct __attribute__((packed)) Packed {
    unsigned char marker;
    unsigned long count;
};

#pragma pack(push, 2)
struct PragmaPacked {
    unsigned char marker;
    unsigned long count;
};
#pragma pack(pop)

struct FieldPacked {
    unsigned char marker;
    unsigned long count __attribute__((packed));
};

struct __attribute__((aligned(32))) RecordAligned {
    unsigned char marker;
};

struct TypeAligned {
    _Alignas(long double) unsigned char marker;
};

struct Overaligned {
    _Alignas(8192) unsigned char marker;
};

typedef unsigned long AlignedCount __attribute__((aligned(32)));
struct TypedefField {
    AlignedCount count;
};

typedef struct { unsigned char marker; } AlignedAlias __attribute__((aligned(32)));

int rejected(struct aligned_payload payload, struct Packed packed);
__UINT64_TYPE__ read_aligned(struct aligned_payload payload);
int rejected_pragma(struct PragmaPacked packed);
int rejected_field(struct FieldPacked packed);
int rejected_record(struct RecordAligned record);
int rejected_type(struct TypeAligned record);
int rejected_overaligned(struct Overaligned record);
int rejected_typedef(struct TypedefField record);
int rejected_alias(AlignedAlias record);
