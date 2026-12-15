import hashlib
import pytest
from tests import test_t37_receipt_lineage as t
from tests.test_t37_receipt_lineage import dmn
from comsol_mcp import _g3_managed_models as models

def invoke(d, name, args, key, ref=None, wrapped=True):
    outer = "operation_call" if wrapped else name
    body = {"operation_id":name,"arguments":args} if wrapped else args
    rev = d["service"].ledger._models[ref["model_tag"]].revision if ref else None
    ans = t._dispatch_managed(d["daemon"],outer,body,project_id=d["project_id"],
        session_id=d["session_id"],model_ref=ref,revision=rev,request_id=key,idempotency_key=key)
    code = "OK" if ans["success"] else t.refusal_code(ans)[0]
    print(key,name,code)
    rec = t.receipt(d,ans)
    print("receipt",rec["operation"],rec["status"])
    assert rec["operation"]==outer and rec["metadata"]["arguments"]==body
    assert rec["metadata"]["execution"]["project_id"]==d["project_id"]
    assert rec["result"]["success"]==ans["success"]
    if ans["success"]:
        assert rec["status"]=="SUCCEEDED"
    return ans

@pytest.mark.parametrize("source",["published","registered","direct_load","swapped"])
def test_path(dmn,source):
    d=dmn
    print("source",source)
    dest="model.mph"
    path=d["root"]/dest
    if source=="published":
        owner=t.create_model(d,"Owner","create")
        d["worker"].models[owner["model_tag"]]._save_payload=b"old"
        first=invoke(d,"model.save",{"destination":dest,"overwrite":False},"publish",owner)
    else:
        path.write_bytes(t.synthetic_mph_bytes(b"old"))
        first=invoke(d,"artifact.register",{"project_id":d["project_id"],"idempotency_key":"register",
            "path":dest,"role":"saved_model","classification":"project_local","artifact_type":t.MPH_MEDIA,
            "format_version":t.MPH_FORMAT},"register",wrapped=False)
        assert not d["store"].list_metadata("save_targets")
    assert first["success"]
    aid=first["data"]["artifact_id"]
    load=invoke(d,"model.load",{"artifact_id":aid},"load",wrapped=source!="direct_load")
    assert load["success"] and load["data"]["sha256"]==aid
    ref=load["execution"]["model_ref"]
    base=t.baseline_row(d,ref)
    evidence=models._baseline_load_evidence(base,ref,d["project_id"])
    verdict=models._load_receipt_verification(dict(operation_store=d["store"],model_ref=ref,project_id=d["project_id"]),evidence)
    print("authority",verdict)
    assert verdict == ("PROVEN", "")
    old=path.read_bytes()
    assert hashlib.sha256(old).hexdigest()==aid
    if source=="swapped":
        inode=path.stat().st_ino
        other=path.with_suffix(".tmp")
        other.write_bytes(old)
        other.replace(path)
        assert path.stat().st_ino!=inode
    obj=d["worker"].models[ref["model_tag"]]
    obj._save_payload=b"changed"
    calls=list(obj.calls)
    out=invoke(d,"model.save",{"destination":dest,"overwrite":True},"overwrite",ref)
    if source=="swapped":
        assert not out["success"] and path.read_bytes()==old and obj.calls==calls
        assert t.refusal_code(out)[0] == "TARGET_OBJECT_CHANGED"
    else:
        assert out["success"] and path.read_bytes()!=old
        assert hashlib.sha256(path.read_bytes()).hexdigest()==out["data"]["sha256"]
        assert t.baseline_row(d,ref)["load_lineage"]["load_operation_id"]==load["execution"]["operation_id"]
