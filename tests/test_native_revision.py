import json
from pathlib import Path

from qatlib_env import native_revision


def setup_native(tmp_path, count=2):
    cache=tmp_path/"cache"; (cache/"artifacts").mkdir(parents=True)
    package="Qatlib"; revision="a"*40; toolchain="leanprover/lean4:v4.35.0"
    directory=cache/"outputs"/package; directory.mkdir(parents=True)
    rows=[]
    for i in range(count):
        dep=f"{i+1:016x}"; archive=f"{i+7:016x}.ltar"
        rows.append([dep,archive]); (cache/"artifacts"/archive).write_bytes(b"native fixture")
        (directory/(dep+".json")).write_text(json.dumps({"data":archive}))
    manifest=tmp_path/"exact.jsonl"
    manifest.write_text('"2026-03-17"\n'+"\n".join(json.dumps(row) for row in rows)+"\n")
    assert native_revision.record(cache,package,revision,toolchain,manifest)
    return cache,package,revision,toolchain,rows,manifest


def test_exact_native_cache_receipt_requires_every_module_and_registered_mapping(tmp_path):
    cache,package,revision,tc,rows,_=setup_native(tmp_path)
    assert native_revision.is_complete(cache,package,revision,tc,2)
    assert not native_revision.is_complete(cache,package,revision,tc,3)
    assert not native_revision.is_complete(cache,package,revision,tc,None)
    assert not native_revision.is_complete(cache,package,"b"*40,tc,2)
    assert not native_revision.is_complete(cache,package,revision,"other",2)
    dep,archive=rows[0]
    mapping=cache/"outputs"/package/(dep+".json")
    mapping.write_text(json.dumps({"data":"f"*16+".ltar"}))
    assert not native_revision.is_complete(cache,package,revision,tc,2)
    mapping.write_text(json.dumps({"data":archive}))
    (cache/"artifacts"/archive).unlink()
    assert not native_revision.is_complete(cache,package,revision,tc,2)


def test_duplicate_or_legacy_mapping_is_not_recorded(tmp_path):
    cache,package,revision,tc,rows,manifest=setup_native(tmp_path)
    manifest.write_text('"2026-03-17"\n'+json.dumps(rows[0])+"\n"+json.dumps(rows[0]))
    assert not native_revision.record(cache,package,"b"*40,tc,manifest)
    manifest.write_text('"2026-03-17"\n'+json.dumps([rows[0][0],"a"*16+".olean"]))
    assert not native_revision.record(cache,package,"b"*40,tc,manifest)
