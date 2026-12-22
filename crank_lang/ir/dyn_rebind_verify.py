"""Recheck the source type and borrowed roots of shared trait copies."""
from crank_lang.ir.pass_verify import failure


def rebound(ir, stage, name, binding):
    value = binding.children[0]
    if value.kind not in {"member", "name"} or not ir.binding_info:
        return
    target = ir.binding_info.get(binding.attrs.get("binding"))
    base = value.children[0] if value.kind == "member" and value.children else value
    source = ir.binding_info.get(base.attrs.get("binding"))
    if (base.kind != "name" or not source or not target or source["name"] != base.value
            or source["type"] != base.attrs.get("resolved") or target["type"] != value.attrs.get("resolved")
            or not target["type"].name.startswith("dyn$") or not value.attrs.get("dyn_argument")):
        failure(stage, name, binding, "invalid shared trait copy")
    if value.kind == "member":
        record = ir.records.get(source["type"].name)
        if not record or not any(field.value == value.value and field.attrs.get("dyn_trait")
                                 and field.attrs["type"] == target["type"] for field in record.children):
            failure(stage, name, value, "shared trait copy lacks a matching field")
    roots = source.get("origins", {base.attrs["binding"]})
    if not roots or not roots.issubset(target.get("origins", ())):
        failure(stage, name, binding, "shared trait copy omits its lender origin")
