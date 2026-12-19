import hashlib
import io
import json
import tarfile

import pytest

from qatlib.cli import main


def _archive(tmp_path, filename="docs/index.html", *, symlink=False, digest=None, kind="html"):
    archive = tmp_path / "docs.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        entry = tarfile.TarInfo(filename)
        if symlink:
            entry.type = tarfile.SYMTYPE
            entry.linkname = "../untrusted"
        else:
            entry.size = 2
        tar.addfile(entry, None if symlink else io.BytesIO(b"ok"))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema": 1, "snapshot": "snapshot-1", "kind": kind,
                                    "archive": archive.name, "sha256": digest or
                                    hashlib.sha256(archive.read_bytes()).hexdigest()}))
    return manifest


def _restore(tmp_path, manifest):
    return main(["cache", "restore-docs", "--snapshot", "snapshot-1", "--to", str(tmp_path / "target"),
                 "--manifest", str(manifest), "--json"])


@pytest.mark.parametrize(("kind", "path"), [("html", "docs/index.html"), ("analysis", "分析/index.sqlite")])
def test_snapshot_installs_atomically_without_lean(tmp_path, capsys, kind, path):
    manifest = _archive(tmp_path, path, kind=kind)
    assert _restore(tmp_path, manifest) == 0
    target = tmp_path / "target"
    assert (target / path).read_bytes() == b"ok"
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "restored" and result["kind"] == kind
    assert _restore(tmp_path, manifest) == 1
    assert json.loads(capsys.readouterr().out)["category"] == "snapshot_target"


@pytest.mark.parametrize("options", [
    {"filename": "../escape"}, {"filename": "doc:stream"}, {"filename": "doc", "symlink": True},
    {"digest": "0" * 64},
])
def test_corruption_leaves_no_partially_restored_directory(tmp_path, capsys, options):
    assert _restore(tmp_path, _archive(tmp_path, **options)) == 1
    assert json.loads(capsys.readouterr().out)["category"] == "snapshot_corrupt"
    assert not (tmp_path / "target").exists() and not (tmp_path / "escape").exists()


def test_missing_manifest_is_clean_miss(tmp_path, capsys):
    assert _restore(tmp_path, tmp_path / "missing.json") == 69
    assert json.loads(capsys.readouterr().out)["status"] == "miss"


def test_invalid_manifest_field_returns_corruption(tmp_path, capsys):
    assert _restore(tmp_path, _archive(tmp_path, kind=["invalid"])) == 1
    assert json.loads(capsys.readouterr().out)["category"] == "snapshot_corrupt"
