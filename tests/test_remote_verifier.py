import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from qatlib_lsp import remote


def test_exact_local_import_closure_and_public_lock(tmp_path):
    p=tmp_path/"QatlibDev";p.mkdir()
    (p/"A.lean").write_bytes(b"module\npublic import QatlibDev.B\nimport Qatlib.Papers.Fixture\n")
    (p/"B.lean").write_text("module\n")
    (p/"Other.lean").write_text("module\n")
    (tmp_path/"lake-manifest.json").write_text(json.dumps({"packages":[{"name":"Qatlib","rev":"a"*40}]}))
    assert remote.pinned_public(tmp_path)=="a"*40
    files=remote.source_group(tmp_path,["QatlibDev/A.lean"],"QatlibDev")
    assert sorted(files)==["QatlibDev/A.lean","QatlibDev/B.lean"]
    with pytest.raises(remote.RemoteError,match="outside"):
        remote.source_group(tmp_path,["Other.lean"],"QatlibDev")
    (p/"B.lean").unlink()
    with pytest.raises(remote.RemoteError,match="missing"):
        remote.source_group(tmp_path,["QatlibDev/A.lean"],"QatlibDev")


def test_revision_mismatch_is_not_submitted():
    c=remote.Client(remote.DEFAULT_URL)
    c.request=Mock(return_value=(200,{"status":"ready","revision":"b"*40},{}))
    with pytest.raises(remote.RemoteError,match="snapshot"):
        c.check({"QatlibDev/A.lean":"module\n"},"a"*40,"qat_test-token",timeout=10)
    assert c.request.call_count==2
    assert all(len(x.args)==1 for x in c.request.call_args_list)
    assert c.request.call_args.args==("/api/verifier/revisions/"+"a"*40,)


def make_client(final,revision="a"*40):
    c=remote.Client(remote.DEFAULT_URL)
    files={"QatlibDev/A.lean":"module\n"}
    digest=hashlib.sha256(remote.encode_files(files)).hexdigest()
    if isinstance(final.get("result"),dict):
        final["result"]={"digest":digest,"exit_code":0,"image":"sha256:"+"f"*64,**final["result"]}
    c.request=Mock(side_effect=[
        (200,{"status":"ready","revision":revision},{}),
        (202,{"id":"1"*32},{}),
        (200,{"state":"running","revision":revision,"digest":digest},{}),
        (200,{"revision":revision,"digest":digest,**final},{}),
    ])
    return c,files


def test_success_requires_exact_result_and_actual_audit():
    c,files=make_client({"state":"passed","result":{"diagnostic":"AXIOM_AUDIT_OK modules=1 declarations=1"}})
    result=c.check(files,"a"*40,"qat_test-token",timeout=10,sleep=lambda _:None)
    assert result["status"]=="passed" and result["source_digest"]==hashlib.sha256(remote.encode_files(files)).hexdigest()
    assert c.request.call_args_list[1].args[2]["files"]==files
    for final in [{"state":"passed","result":{"diagnostic":"green"}},{"state":"passed","digest":"b"*64,"result":{"diagnostic":"AXIOM_AUDIT_OK"}}]:
        c,files=make_client(final)
        with pytest.raises(remote.RemoteError):
            c.check(files,"a"*40,"qat_test-token",timeout=10,sleep=lambda _:None)
    c,files=make_client({"state":"failed","result":{"diagnostic":"unknown identifier"}})
    assert c.check(files,"a"*40,"qat_test-token",timeout=10,sleep=lambda _:None)["status"]=="failed"


def test_alternate_origin_needs_explicit_token_and_url_is_strict():
    with pytest.raises(remote.RemoteError,match="explicit"):
        remote.credential("https://other.example",{})
    for url in ["http://host","https://" + "fixture-user" + ":" + "fixture-pass" + "@host","https://host/api","https://host?token=x"]:
        with pytest.raises(remote.RemoteError):
            remote.normalize_url(url)
    assert remote.credential("https://other.example",{"QATLIB_VERIFIER_PAT":"qat_"+"x"*20})=="qat_"+"x"*20


def test_first_parent_aliases_stop_before_any_lean_or_lock_change(tmp_path):
    import subprocess
    from qatlib_lsp.revisions import aliases
    repo=tmp_path/"public";repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git","-C",str(repo),*args],text=True).strip()
    git("init","-q");git("config","user.name","Fixture");git("config","user.email","fixture@example.org")
    (repo/"Qatlib").mkdir();(repo/"Qatlib.lean").write_text("module\n")
    (repo/"Qatlib/A.lean").write_text("def a := 1\n");(repo/"lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
    (repo/"lake-manifest.json").write_text("{}\n")
    def commit(name):
        git("add",".");git("commit","-qm",name);return git("rev-parse","HEAD")
    base=commit("base")
    (repo/"Qatlib/README.md").write_text("documentation");first=commit("docs")
    (repo/"README.md").write_text("portal");second=commit("portal")
    (repo/"lake-manifest.json").write_text('{"packages":[]}');math=commit("lock")
    (repo/"README.md").write_text("later docs");head=commit("later")
    actual=aliases(repo,base,head)
    assert actual["aliases"]=={first:base,second:base}
    assert actual["stopped_at"]=={"revision":math,"math_paths":["lake-manifest.json"]}

def test_doc_only_alias_keeps_requested_and_effective_revision():
    active="a"*40;request="b"*40
    c=remote.Client(remote.DEFAULT_URL);files={"QatlibDev/A.lean":"module\n"}
    digest=hashlib.sha256(remote.encode_files(files)).hexdigest()
    c.request=Mock(side_effect=[
        (200,{"status":"ready","revision":active},{}),
        (200,{"requested_revision":request,"effective_revision":active,"active_revision":active,"supported":True},{}),
        (202,{"id":"1"*32,"requested_revision":request,"effective_revision":active},{}),
        (200,{"state":"passed","revision":active,"digest":digest,
              "result":{"digest":digest,"exit_code":0,"image":"sha256:"+"f"*64,"diagnostic":"AXIOM_AUDIT_OK modules=1 declarations=1"}},{}),
    ])
    result=c.check(files,request,"qat_test-token",timeout=10,sleep=lambda _:None)
    assert result["requested_revision"]==request and result["effective_revision"]==active
    assert c.request.call_args_list[2].args[2]["revision"]==request
