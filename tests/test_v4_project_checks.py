"""Project-owned independent audit and cache readback contracts."""
from pathlib import Path
from unittest.mock import patch

import pytest

from qatlib_env import workspace
from qatlib_env.config import load_config
from qatlib_env.validation import load_verification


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
