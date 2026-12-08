"""Project-owned independent audit and exact promotion lock contracts."""
import argparse
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from qatlib_env import promotion, workspace
from qatlib_env.config import load_config
from qatlib_env.validation import load_verification
from qatlib_search.promotion import check_duplicates


def test_single_library_audit_is_mandatory_and_no_test_target(tmp_path):
    (tmp_path/"lakefile.toml").write_text('name="Example"\n[[lean_lib]]\nname="Example"\n')
    (tmp_path/"qatlib-env.toml").write_text('[validation]\naudit=["lake","exe","audit","{modules}"]\n')
    config=load_verification(tmp_path)
    assert not config.runs_test
    assert config.audit_commands()==[["lake","exe","audit"]]
    calls=[]
    assert workspace.run_verification(tmp_path,{},["Example.X"],executor=calls.append)==(False,True)
    assert calls==[["lake","exe","audit","Example.X"]]
    with pytest.raises(RuntimeError,match="failed audit"):
        workspace.run_verification(tmp_path,{},executor=lambda _: (_ for _ in ()).throw(RuntimeError("failed audit")))


def test_legacy_driver_preserved_and_local_override_rejected(tmp_path):
    (tmp_path/"lakefile.toml").write_text('name="Example"\ntestDriver="test"\n')
    assert load_verification(tmp_path).runs_test
    (tmp_path/"qatlib-env.toml").write_text('[validation]\ntest=false\n')
    with pytest.raises(ValueError,match="requires an independent audit"):
        load_verification(tmp_path)
    (tmp_path/".qatlib-env.local.toml").write_text('[validation]\naudit=["true"]\n')
    with pytest.raises(ValueError,match="project configuration"):
        load_config(tmp_path)


def test_declared_lint_hooks_are_argv_not_shell(tmp_path):
    from qatlib_env.ci import lint_hooks
    (tmp_path/"qatlib-env.toml").write_text('[ci]\nlint=[["python","-m","myproject.metadata"],["python","check.py"]]\n')
    assert lint_hooks(tmp_path)==[["python","-m","myproject.metadata"],["python","check.py"]]


def test_expected_revision_and_unrelated_lock_drift_restore_manifest(tmp_path):
    lock=tmp_path/"lake-manifest.json"
    original={"packages":[{"name":"Upstream","rev":"a"*40},{"name":"Other","rev":"b"*40}]}
    lock.write_text(json.dumps(original))
    before=lock.read_bytes()
    args=argparse.Namespace(action="bump-lock",package="Upstream",source=None,root=None,source_root=None,expected_rev="c"*40)
    for actual,other,diagnostic in [("d","b","expected"),("c","d","non-target")]:
        def update(*a,**kw):
            contents={"packages":[{"name":"Upstream","rev":actual*40},{"name":"Other","rev":other*40}]}
            lock.write_text(json.dumps(contents))
        with patch.object(workspace,"run",side_effect=update),patch.object(workspace,"environment",return_value={"LAKE_PKG_URL_MAP":"local"}):
            with pytest.raises(ValueError,match=diagnostic):
                promotion.execute(tmp_path,args)
        assert lock.read_bytes()==before


def test_same_relative_module_collision_and_renamed_source_retirement(tmp_path):
    a,b=tmp_path/"a",tmp_path/"b"
    for root,lib,text in [(a,"Dev","def Dev.old := 1\n"),(b,"Public","def Public.new := 2\n")]:
        (root/lib).mkdir(parents=True)
        (root/lib/"Basic.lean").write_text(text)
    errors,stats=check_duplicates(a,b,source_root="Dev",public_root="Public",
                                  renames=({"old":"Dev.old","new":"Public.new","reason":"renamed"},))
    assert stats["colliding_module_paths"]==1
    assert any("conflicting module path" in x for x in errors)
    assert any("mapped retired source remains" in x for x in errors)

def test_cache_publication_requires_byte_exact_readback(tmp_path):
    from qatlib_env.ci import publish_and_verify_mapping
    manifest = tmp_path / "manifest.jsonl"
    readback = tmp_path / "readback.jsonl"
    manifest.write_bytes(b"verified manifest\n")
    url = "https://example.invalid/cache"
    for data in (manifest.read_bytes(), b"altered manifest\n", None):
        if readback.exists():
            readback.unlink()
        calls = []
        def command(argv, **kwargs):
            calls.append(argv)
            if "--output" in argv and data is not None:
                Path(argv[argv.index("--output") + 1]).write_bytes(data)
        with patch.object(workspace, "run", side_effect=command):
            if data == manifest.read_bytes():
                publish_and_verify_mapping(tmp_path, {}, manifest, url, readback)
            else:
                with pytest.raises(ValueError, match="readback differs"):
                    publish_and_verify_mapping(tmp_path, {}, manifest, url, readback)
        assert len(calls) == 2
        assert calls[0][-1] == calls[1][-1] == url
