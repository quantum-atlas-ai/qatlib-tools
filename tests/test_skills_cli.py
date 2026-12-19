import json
from pathlib import Path
import subprocess
import sys
from zipfile import Path as ZipPath, ZipFile

import pytest

from qatlib import _skill_catalog as catalog
from qatlib._commands import skills
from qatlib.cli import main
from qatlib.env.file_lock import locked_file


BUNDLED = Path(__file__).resolve().parents[1] / "skills/qatlib"
REFERENCES = sorted(f"references/{path.name}" for path in (BUNDLED / "references").glob("*.md"))


def invoke(capsys, *args, code=0):
    assert main([*map(str, args), "--json"]) == code
    result = json.loads(capsys.readouterr().out)
    assert result["schema"] == 1
    assert result["exit_code"] == code
    return result["data"]


def skill_command(capsys, root, action, *options, code=0):
    return invoke(capsys, "skills", action, *options, "--dir", root, code=code)


def write_manifest(path, record):
    (path / catalog.MANIFEST).write_bytes(catalog.canonical_json(record))


def historical_copy(path, version="0.2.0"):
    manifest = json.loads((path / catalog.MANIFEST).read_bytes())
    relative = "references/cache-ops.md"
    content = b"# Older version of this reference\n"
    (path / relative).write_bytes(content)
    manifest["files"] = [catalog.file_record(relative, content) if entry["path"] == relative else entry
                         for entry in manifest["files"]]
    manifest["bundle_sha256"] = catalog.digest(manifest["files"])
    manifest.update(package_version=version, version_order=catalog.version_order(version))
    write_manifest(path, manifest)
    return content


def test_bundled_router_and_all_references(capsysbinary):
    listing = invoke(capsysbinary, "skills", "list")
    assert listing["source"] == "checkout"
    assert [entry["name"] for entry in listing["skills"]] == ["qatlib"]
    assert main(["skills", "get", "qatlib"]) == 0
    assert capsysbinary.readouterr().out == (BUNDLED / "SKILL.md").read_bytes()
    assert invoke(capsysbinary, "skills", "get", "qatlib", "--references")["references"] == REFERENCES
    for relative in REFERENCES:
        path = Path(relative)
        for alias in (relative, path.name, path.stem):
            assert main(["skills", "get", "qatlib", "--reference", alias]) == 0
            assert capsysbinary.readouterr().out == (BUNDLED / relative).read_bytes()
    result = invoke(capsysbinary, "skills", "path", "qatlib")
    assert Path(result["skill_dir"]) == BUNDLED
    for options in ([], ["qatlib"]):
        docs = invoke(capsysbinary, "docs", "--skill-path", *options)
        assert docs["skill"] == "qatlib"
        assert docs["path"] == result["path"]


@pytest.mark.parametrize("relative", [
    "../verify-and-ci.md", "./references/verify-and-ci.md", "references//verify-and-ci.md",
    "references/../SKILL.md", "references/./verify-and-ci.md", "/references/verify-and-ci.md",
    "references\\verify-and-ci.md", "C:\\verify-and-ci.md", "VERIFY-AND-CI", "references/verify-and-ci.MD",
    "references/absent.md", "SKILL.md",
])
def test_reference_requires_an_exact_catalog_entry(capsys, relative):
    invoke(capsys, "skills", "get", "qatlib", "--reference", relative, code=2)


def test_zip_resources_can_be_read_without_a_disk_path(tmp_path, monkeypatch, capsys):
    source = catalog.load_catalog()
    archive = tmp_path / "resources.zip"
    with ZipFile(archive, "w") as writer:
        record = {"schema": 1, "package_version": source.package_version, "version_order": source.version_order,
                  "skills": list(source.entries.values())}
        writer.writestr("skills/catalog.json", catalog.canonical_json(record))
        for entry in source.entries["qatlib"]["files"]:
            relative = entry["path"]
            writer.writestr(f"skills/qatlib/{relative}", source.read("qatlib", relative))
    with ZipFile(archive) as reader:
        monkeypatch.setattr(catalog, "files", lambda name: ZipPath(reader))
        assert invoke(capsys, "skills", "get", "qatlib", "--reference", "cache-ops")["source"] == "package"
        for command in (("skills", "path", "qatlib"), ("docs", "--skill-path")):
            assert invoke(capsys, *command, code=1)["category"] == "resource_not_on_disk"


def test_missing_packaged_catalog_never_falls_back(tmp_path, monkeypatch, capsys):
    (tmp_path / "skills").mkdir()
    monkeypatch.setattr(catalog, "files", lambda name: tmp_path)
    assert invoke(capsys, "skills", "list", code=1)["category"] == "invalid_catalog"


def test_default_root_and_read_only_previews(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    invoke(capsys, "skills", "installed", code=2)
    (tmp_path / ".git").write_text("gitdir: /linked/worktree\n", encoding="utf-8")
    data = invoke(capsys, "skills", "installed")
    assert Path(data["root"]) == tmp_path / ".agents/skills"
    assert data["root_source"] == "project"
    assert not data["items"]
    first = invoke(capsys, "skills", "install", "qatlib", "--dry-run")
    second = invoke(capsys, "skills", "install", "qatlib", "-C", tmp_path, "--dry-run")
    assert first["plan_digest"] == second["plan_digest"]
    assert first["applicable"] and first["planned_writes"] and not first["writes"]
    for action in ("update", "uninstall"):
        preview = invoke(capsys, "skills", action, "qatlib", "--dry-run")
        assert not preview["writes"]
        assert preview["applicable"] == (action == "uninstall")
    assert not (tmp_path / ".agents").exists()
    invoke(capsys, "skills", "install", "--all")
    assert (tmp_path / ".agents/skills/qatlib/SKILL.md").is_file()
    child = tmp_path / "child"
    child.mkdir()
    monkeypatch.chdir(child)
    invoke(capsys, "skills", "installed", code=2)
    assert invoke(capsys, "skills", "installed", "-C", "..")["items"]


@pytest.mark.parametrize("options", [[], ["--all", "qatlib"], ["QATLIB"], ["../qatlib"], ["con"]])
def test_invalid_selection_is_a_usage_error(tmp_path, capsys, options):
    root = tmp_path / "skills"
    skill_command(capsys, root, "install", *options, code=2)
    assert not root.exists()


def test_install_update_and_trash(tmp_path, monkeypatch, capsys):
    root = tmp_path / "explicit"
    target = root / "qatlib"
    assert skill_command(capsys, root, "install", "--all")["items"][0]["outcome"] == "installed"
    for relative in ("SKILL.md", *REFERENCES):
        assert (target / relative).read_bytes() == (BUNDLED / relative).read_bytes()
    installed = skill_command(capsys, root, "installed")["items"][0]
    assert installed["state"] == "managed_current" and installed["bundle_matches"]
    assert not skill_command(capsys, root, "install", "qatlib")["writes"]
    previous = historical_copy(target)
    (root / "foreign").mkdir()
    assert skill_command(capsys, root, "install", "qatlib", code=1)["items"][0]["state"] == "managed_older"
    update = skill_command(capsys, root, "update", "--all")
    item, = update["items"]
    assert item["outcome"] == "updated"
    backup = Path(item["backup_path"])
    assert (backup / "references/cache-ops.md").read_bytes() == previous
    assert catalog.load_catalog().read("qatlib", "references/cache-ops.md") == (target / "references/cache-ops.md").read_bytes()
    assert not skill_command(capsys, root, "update", "qatlib")["writes"]

    recycled = tmp_path / "recycled"
    monkeypatch.setattr(skills.trash, "trash", lambda path: path.rename(recycled))
    assert skill_command(capsys, root, "uninstall", "--all", "--dry-run")["applicable"]
    assert not recycled.exists()
    assert skill_command(capsys, root, "uninstall", "--all")["items"][0]["outcome"] == "uninstalled"
    assert not target.exists() and (recycled / catalog.MANIFEST).is_file()
    assert backup.exists() and (root / "foreign").is_dir()
    assert not skill_command(capsys, root, "uninstall", "qatlib")["writes"]


@pytest.mark.parametrize("change,state", [
    ("modified", "modified"), ("missing", "modified"), ("extra", "modified"),
    ("corrupt", "invalid"), ("removed_manifest", "unmanaged"),
])
def test_preserves_unmanaged_or_changed_copy(tmp_path, capsys, change, state):
    root = tmp_path / "skills"
    target = root / "qatlib"
    skill_command(capsys, root, "install", "qatlib")
    manifest = target / catalog.MANIFEST
    reference = target / "references/cache-ops.md"
    if change == "modified":
        reference.write_bytes(b"my edits")
    elif change == "missing":
        reference.rename(tmp_path / "removed.md")
    elif change == "extra":
        (target / "references/extra.md").touch()
    elif change == "corrupt":
        manifest.write_bytes(b"{}")
    elif change == "removed_manifest":
        manifest.rename(tmp_path / "removed.json")
    snapshot = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    for action in ("install", "update", "uninstall"):
        item = skill_command(capsys, root, action, "qatlib", code=1)["items"][0]
        assert item["state"] == state
        if change == "removed_manifest":
            assert item["diagnostics"][0]["category"] == "unmanaged_identical"
    assert snapshot == {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("version,state", [("999999.0", "managed_newer"), ("0.1.0+local", "managed_unknown")])
def test_prevents_downgrade_and_unknown_version_updates(tmp_path, capsys, version, state):
    root = tmp_path / "skills"
    skill_command(capsys, root, "install", "qatlib")
    historical_copy(root / "qatlib", version)
    item = skill_command(capsys, root, "update", "qatlib", code=1)["items"][0]
    assert item["state"] == state
    assert item["diagnostics"][0]["category"] == "downgrade_or_unknown"


def test_retired_skills_can_be_explicitly_uninstalled(tmp_path, monkeypatch, capsys):
    root = tmp_path / "skills"
    skill_command(capsys, root, "install", "qatlib")
    retired = root / "retired"
    (root / "qatlib").rename(retired)
    manifest = json.loads((retired / catalog.MANIFEST).read_bytes())
    write_manifest(retired, {**manifest, "name": "retired"})
    assert skill_command(capsys, root, "installed")["items"][0]["state"] == "managed_retired"
    assert not skill_command(capsys, root, "update", "--all")["items"]
    monkeypatch.setattr(skills.trash, "trash", lambda path: path.rename(tmp_path / "recycled"))
    assert skill_command(capsys, root, "uninstall", "retired")["items"][0]["outcome"] == "uninstalled"


def test_preexisting_case_alias_is_a_conflict(tmp_path, capsys):
    root = tmp_path / "skills"
    alias = root / "Qatlib"
    alias.mkdir(parents=True)
    data = skill_command(capsys, root, "install", "qatlib", code=1)
    assert data["items"][0]["diagnostics"][0]["category"] == "name_collision"
    assert list(root.iterdir()) == [alias]


def test_rejects_redirected_root_and_installed_directory(tmp_path, capsys):
    physical = tmp_path / "physical"
    physical.mkdir()
    redirect = tmp_path / "redirect"
    if sys.platform == "win32":
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(redirect), str(physical)], capture_output=True)
        assert result.returncode == 0, result.stderr
    else:
        redirect.symlink_to(physical, target_is_directory=True)
    assert skill_command(capsys, redirect / "nested", "install", "qatlib", code=1)["category"] == "unsafe_root"
    root = tmp_path / "skills"
    root.mkdir()
    redirect.rename(root / "qatlib")
    assert skill_command(capsys, root, "install", "qatlib", code=1)["items"][0]["state"] == "unmanaged"
    assert not list(physical.iterdir())


def test_lock_contention_and_dry_run_never_trash(tmp_path, monkeypatch, capsys):
    root = tmp_path / "skills"
    skill_command(capsys, root, "install", "qatlib")

    def forbidden(*args):
        pytest.fail("preview invoked Trash")

    monkeypatch.setattr(skills.trash, "probe", forbidden)
    monkeypatch.setattr(skills.trash, "trash", forbidden)
    with locked_file(root / skills.CONTROL / "lock"):
        preview = skill_command(capsys, root, "uninstall", "qatlib", "--dry-run")
        assert preview["applicable"] and not preview["writes"]
        result = skill_command(capsys, root, "uninstall", "qatlib", code=75)
        assert result["category"] == "lock_busy"
        assert not result["writes"]
    assert (root / "qatlib/SKILL.md").is_file()


def test_interrupted_update_recovers_on_next_write(tmp_path, monkeypatch, capsys):
    root = tmp_path / "skills"
    target = root / "qatlib"
    skill_command(capsys, root, "install", "qatlib")
    historical_copy(target)
    move = skills._move

    def interrupt(source, destination):
        if source.name == "new":
            raise KeyboardInterrupt
        move(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(skills, "_move", interrupt)
        skill_command(capsys, root, "update", "qatlib", code=130)
    assert not target.exists()
    pending = skill_command(capsys, root, "installed")["pending_transactions"]
    assert len(pending) == 1
    assert skill_command(capsys, root, "update", "qatlib", "--dry-run")["pending_transactions"] == pending
    assert not target.exists()
    result = skill_command(capsys, root, "update", "qatlib")
    assert result["recovered_transactions"] == pending
    assert result["items"][0]["outcome"] == "updated"


def test_update_does_not_replace_a_concurrently_created_target(tmp_path, monkeypatch, capsys):
    root = tmp_path / "skills"
    target = root / "qatlib"
    skill_command(capsys, root, "install", "qatlib")
    historical_copy(target)
    move = skills._move

    def insert(source, destination):
        if source.name == "new":
            destination.mkdir()
        move(source, destination)

    monkeypatch.setattr(skills, "_move", insert)
    result = skill_command(capsys, root, "update", "qatlib", code=1)
    assert result["category"] == "recovery_required"
    assert target.is_dir() and not list(target.iterdir())
    backup = Path(result["items"][0]["backup_path"])
    assert (backup / catalog.MANIFEST).is_file()
    assert (backup.parent / "new" / catalog.MANIFEST).is_file()


def test_failed_trash_restores_original_skill(tmp_path, monkeypatch, capsys):
    root = tmp_path / "skills"
    skill_command(capsys, root, "install", "qatlib")

    def unavailable(path):
        raise skills.trash.TrashError("Recycle Bin unavailable")

    monkeypatch.setattr(skills.trash, "trash", unavailable)
    result = skill_command(capsys, root, "uninstall", "qatlib", code=1)
    assert not result["pending_transactions"]
    assert (root / "qatlib" / catalog.MANIFEST).is_file()
    assert result["items"][0]["diagnostics"][0]["message"] == "Recycle Bin unavailable"
