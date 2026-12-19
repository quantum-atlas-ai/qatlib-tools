from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest
from qatlib.verifier.check import check


def test_every_uploaded_module_is_built_and_audited_before_its_consumer(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path(".lake").mkdir()
    consumer = Path("Assigned.lean")
    consumer.touch()
    calls = []

    def run(args):
        calls.append(args)
        if len(calls) == 2:
            audit = Path(args[3]).read_text()
            assert "import all «Paper».«Appendix»" in audit
            assert "[`«Paper».«Main», `«Paper».«Appendix»]" in audit
            assert "collectAxioms decl" in audit
        return subprocess.CompletedProcess(args, 0)

    with patch("qatlib.verifier.check.subprocess.run", side_effect=run):
        assert check(["Paper.Main", "Paper.Appendix", "Paper.Main"], [consumer]) == 0
    assert calls[0] == ["lake", "build", "+Paper.Main:olean", "+Paper.Appendix:olean"]
    assert calls[-1] == ["lake", "--no-build", "lean", "Assigned.lean", "--", "--trust=0"]


@pytest.mark.parametrize("codes", [[7], [0, 8], [0, 0, 9]])
def test_propagates_failed_checks_without_running_later_steps(codes, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path(".lake").mkdir()
    target = Path("Target.lean")
    target.touch()
    with patch("qatlib.verifier.check.subprocess.run",
               side_effect=[subprocess.CompletedProcess([], rc) for rc in codes]) as run:
        assert check(["Paper.Result"], [target]) == codes[-1]
        assert run.call_count == len(codes)


def test_rejects_malformed_target_before_lake():
    with pytest.raises(ValueError):
        check(["Paper.Result\nimport Other"], [])
