import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from xml.etree import ElementTree

import pytest

from qatlib.cli import main
from qatlib.env import runner_ops


LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux systemd and POSIX permissions")
INSTANCE = """
[[instances]]
id = "build-1"
backend = "gitea"
class = "heavy"
state_dir = "/var/lib/demo-runner"
launcher = "/usr/bin/false"
"""
OVERSIZED_PATH = "/" + "a" * 1024
INVALID_PATHS = ("relative.env", "/etc/../my.env", "/etc/./my.env", "/etc//my.env", "/etc/my.env/",
                 "/etc/my env", "/etc/%i.env", "/etc/$TOKEN", "/etc/my.env\nRestart=no", OVERSIZED_PATH)


def snapshot(now=None):
    return {"schema_version": 1, "sampled_at": runner_ops.timestamp(now), "health": "healthy",
            "maintenance": {"state": "completed"}}


def write_fixture(path, data):
    path.write_bytes(json.dumps(data).encode())
    path.chmod(0o600)


def config(path, mode="user", extra=""):
    system = """
runner_user = "nobody"
runner_group = "nogroup"
scope_slice = "demo.slice"
[observer]
group = "operators"
""" if mode == "system" else ""
    path.write_text(f"""
schema_version = 1
mode = "{mode}"
tenant_id = "demo"
unit_prefix = "demo"
qatlib_executable = "/usr/bin/false"
status_dir = "/var/lib/qatlib-status/demo"
{system}{extra}
""", encoding="utf-8")
    return path


def verify_units(*units, root=None):
    verifier = shutil.which("systemd-analyze")
    if verifier:
        options = [f"--root={root}"] if root else []
        check = subprocess.run([verifier, "--man=no", *options, "verify", *map(str, units)],
                               capture_output=True, text=True)
        assert check.returncode == 0, check.stderr
        if root:
            assert not check.stderr, check.stderr


def test_doctor_fixture_and_exit_contract(tmp_path, capsys):
    path = tmp_path.resolve() / "status.json"
    command = ["runner", "doctor", "--snapshot", str(path), "--json"]
    assert main(command) == 69
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == 1 and report["command"] == "runner doctor"
    assert report["data"]["reasons"] == ["snapshot_missing"]
    assert report["data"]["snapshot"] is None
    write_fixture(path, snapshot())
    assert main(command) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["data"]["state"] == "healthy"
    assert report["data"]["schema_version"] == 1 and report["data"]["age_s"] >= 0
    write_fixture(path, snapshot(time.time() - 15000))
    assert main(command) == 69
    report = json.loads(capsys.readouterr().out)
    assert report["data"]["state"] == "stale" and report["data"]["age_s"] >= 14400
    path.write_bytes(b"{corrupt")
    assert main(command) == 69
    assert json.loads(capsys.readouterr().out)["data"]["reasons"] == ["snapshot_invalid"]


@pytest.mark.parametrize("injected", [
    {"schema_version": True}, {"schema_version": 2}, {"env": {"TOKEN": "secret-value"}},
    {"storage": {"tmp": {"logical_bytes": -1}}}, {"storage": {"lane": {"available_bytes": 2**64}}},
    {"storage": {"mirror": {"entries": float("nan")}}}, {"producer_version": "1.2.3+private-sha"},
    {"maintenance": {"state": "completed", "reason": "https://" + "user:secret-value@private.invalid/path"}},
    {"recent": {"source": "/private/job/path"}}, {"network": {"direct": "secret-value"}},
])
def test_snapshot_rejects_non_whitelisted_fields_and_values(tmp_path, injected, capsys):
    path = tmp_path.resolve() / "status.json"
    write_fixture(path, {**snapshot(), **injected})
    assert main(["runner", "doctor", "--snapshot", str(path), "--json"]) == 69
    captured = capsys.readouterr()
    assert "secret-value" not in captured.out + captured.err
    assert "/private/job/path" not in captured.out + captured.err
    assert json.loads(captured.out)["data"]["snapshot"] is None


def test_snapshot_size_and_parent_escape(tmp_path):
    root = tmp_path.resolve()
    path = root / "status.json"
    path.write_bytes(b"x" * (runner_ops.LIMIT + 1))
    path.chmod(0o600)
    assert runner_ops.doctor(path, 60)[0] == 69
    write_fixture(path, snapshot())
    assert runner_ops.doctor(root / "unused" / ".." / path.name, 60)[0] == 69


@LINUX
def test_snapshot_rejects_fifo_links_and_loose_permissions(tmp_path):
    path = tmp_path / "status.json"
    write_fixture(path, snapshot())
    (tmp_path / "file-link").symlink_to(path)
    parent_link = tmp_path / "parent-link"
    parent_link.symlink_to(tmp_path, target_is_directory=True)
    os.mkfifo(tmp_path / "fifo")
    for bad in (tmp_path / "fifo", tmp_path / "file-link", parent_link / path.name):
        assert runner_ops.doctor(bad, 60)[1]["reasons"] == ["snapshot_invalid"]
    path.chmod(0o666)
    assert runner_ops.doctor(path, 60)[0] == 69
    path.chmod(0o600)
    os.link(path, tmp_path / "hardlink")
    assert runner_ops.doctor(path, 60)[0] == 69


@LINUX
def test_snapshot_exchange_preserves_previous_sample_if_replace_fails(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    uid = os.geteuid()
    sample = snapshot()
    runner_ops.write_snapshot(tmp_path, sample, uid=uid)
    target = tmp_path / "status.json"
    initial = target.stat()

    def fail_replace(*args, **kwargs):
        assert args[0].startswith(".status-") and args[1] == "status.json"
        assert kwargs["src_dir_fd"] == kwargs["dst_dir_fd"]
        raise OSError("test write failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError, match="test write failure"):
            runner_ops.write_snapshot(tmp_path, {**sample, "health": "degraded"}, uid=uid)
    assert target.stat().st_ino == initial.st_ino
    assert runner_ops.read_snapshot(target) == sample
    runner_ops.write_snapshot(tmp_path, {**sample, "health": "degraded"}, uid=uid)
    assert target.stat().st_ino != initial.st_ino
    assert runner_ops.read_snapshot(target)["health"] == "degraded"


@pytest.mark.parametrize("edit", [
    ("schema_version = 1", "schema_version = 2"), ('tenant_id = "demo"', 'tenant_id = "../demo"'),
    ('unit_prefix = "demo"', 'unit_prefix = "demo%i"'), ('unit_prefix = "demo"', 'unit_prefix = "demo\\ninvalid"'),
    ('"/usr/bin/false"', '"qatlib"'),
    ('"/usr/bin/false"', '"https://' + 'key:secret-value@private.invalid"'),
    ('"/usr/bin/false"', '"/bin/../usr/bin/false"'), ('mode = "user"', 'mode = "user"\nsecret = "secret-value"'),
])
def test_config_is_closed_and_path_values_are_literal(tmp_path, edit):
    path = config(tmp_path.resolve() / "ops.toml")
    path.write_text(path.read_text().replace(*edit))
    with pytest.raises(runner_ops.RunnerError, match="^invalid_config$"):
        runner_ops.load_config(path)


@pytest.mark.parametrize("name", ["demo.slice", "system-demo-1.slice", "a" * 48 + ".slice",
                                  r"system-qatlas\x2ddev\x2drunner.slice",
                                  r"system-qatlas\x2doq\x2drunner.slice", "a" * 44 + r"\x2d.slice"])
def test_scope_slice_accepts_literal_systemd_names(tmp_path, name):
    path = config(tmp_path / "ops.toml", extra=f"scope_slice = {json.dumps(name)}")
    cfg = runner_ops.load_config(path)
    files, _ = runner_ops.deployment_files(cfg, str(path))
    assert name in files
    assert f"Slice={name}\n" in files["demo-runner@.service"][0]
    assert f"Slice={name}\n" in files["demo-maint.service"][0]


@pytest.mark.parametrize("name", [
    "a" * 49 + ".slice", "a" * 45 + r"\x2d.slice", "demo.scope", "-demo.slice", "demo-.slice",
    "demo--lane.slice", r"system--demo\x2drunner.slice", r"demo\x00.slice", r"demo\x2f.slice",
    r"demo\x2D.slice", r"demo\x7a.slice", r"demo\x2.slice", r"demo\q.slice", r"demo\.slice",
])
def test_scope_slice_rejects_invalid_names(tmp_path, name):
    path = config(tmp_path / "ops.toml", extra=f"scope_slice = {json.dumps(name)}")
    with pytest.raises(runner_ops.RunnerError, match="^invalid_config$"):
        runner_ops.load_config(path)


@pytest.mark.parametrize("prefix", ["a" * 48, "a" * 49, "../shadow", "Demo", "demo%i", "demo\nshadow", 5])
def test_maintenance_prefix_uses_unit_id_rules(tmp_path, prefix):
    path = config(tmp_path / "ops.toml", extra=f"maintenance_unit_prefix = {json.dumps(prefix)}")
    if prefix == "a" * 48:
        assert runner_ops.load_config(path)["maintenance_unit_prefix"] == prefix
    else:
        with pytest.raises(runner_ops.RunnerError, match="^invalid_config$"):
            runner_ops.load_config(path)


@pytest.mark.parametrize("instance_level", [False, True], ids=["template", "instance"])
@pytest.mark.parametrize("field, valid, invalid", [
    ("environment_file", ("/etc/runner.env", "/" + "a" * 1023), (*INVALID_PATHS, 1)),
    ("restart", ("on-failure", "always"), ("no", "on-abnormal", True)),
    ("restart_sec", (1, 300), (0, 301, "10s", 1.5, True)),
    ("kill_signal", ("SIGTERM", "SIGINT"), ("SIGKILL", "sigint", 2)),
    ("timeout_stop_sec", (30, 900, "30s", "900s", "15min"),
     (29, 901, "29s", "901s", "16min", "0min", "5 min", "5h", "030s", "infinity", True)),
    ("kill_mode", ("control-group", "mixed"), ("process", "none", True)),
    ("cpu_weight", (1, 10000), (0, 10001, "idle", True)),
    ("nice", (-20, 19), (-21, 20, "0", True)),
    ("io_scheduling_class", ("best-effort", "idle"), ("realtime", "none", 2)),
    ("io_scheduling_priority", (0, 7), (-1, 8, "7", True)),
])
def test_runner_service_option_bounds(tmp_path, instance_level, field, valid, invalid):
    path = tmp_path / "ops.toml"
    section = INSTANCE if instance_level else ""
    for value in valid:
        cfg = runner_ops.load_config(config(path, extra=f"{section}{field} = {json.dumps(value)}\n"))
        assert (cfg["instances"][0] if instance_level else cfg)[field] == value
    for value in invalid:
        config(path, extra=f"{section}{field} = {json.dumps(value)}\n")
        with pytest.raises(runner_ops.RunnerError, match="^invalid_config$"):
            runner_ops.load_config(path)


@pytest.mark.parametrize("backend, launcher_mode, command", [
    ("gitea", None, "/usr/bin/false daemon"), ("gitea", "daemon-binary", "/usr/bin/false daemon"),
    ("gitea", "wrapper", "/usr/bin/false"), ("github", None, "/usr/bin/false"),
    ("github", "wrapper", "/usr/bin/false"), ("github", "daemon-binary", None),
    ("gitea", "other", None), ("gitea", True, None),
])
def test_launcher_mode_by_backend(tmp_path, backend, launcher_mode, command):
    contents = INSTANCE.replace('backend = "gitea"', f'backend = "{backend}"')
    if launcher_mode is not None:
        contents += f"launcher_mode = {json.dumps(launcher_mode)}\n"
    path = config(tmp_path / "ops.toml", extra=contents)
    if command is None:
        with pytest.raises(runner_ops.RunnerError, match="^invalid_config$"):
            runner_ops.load_config(path)
    else:
        files, _ = runner_ops.deployment_files(runner_ops.load_config(path), str(path))
        assert f"ExecStart={command}\n" in files["demo-runner@build-1.service.d/instance.conf"][0]


@LINUX
@pytest.mark.parametrize("installed", ["", *INVALID_PATHS])
def test_cli_rejects_invalid_installed_config_without_writes(tmp_path, capsys, installed):
    path = config(tmp_path / "ops.toml")
    output = tmp_path / "bundle"
    assert main(["runner", "render", "--config", str(path), "--installed-config", installed,
                 "--output", str(output), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["data"]["reasons"] == ["invalid_config"]
    assert not output.exists()


@LINUX
def test_installed_config_cannot_replace_staged_input_validation(tmp_path, capsys):
    path = config(tmp_path / "ops %.toml")
    output = tmp_path / "bundle"
    assert main(["runner", "render", "--config", str(path), "--installed-config", "/etc/qatlib/demo.toml",
                 "--output", str(output), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["data"]["reasons"] == ["invalid_config"]
    assert not output.exists()


@LINUX
@pytest.mark.parametrize("mode", ["user", "system"])
def test_render_modes_manifest_and_exclusivity(tmp_path, mode):
    path = config(tmp_path / "ops.toml", mode, """
[[instances]]
id = "build-1"
backend = "gitea"
class = "heavy"
state_dir = "/var/lib/demo-runner"
launcher = "/usr/bin/false"
[instances.resources]
cpu_quota = "200%"
memory_max = "4G"
tasks_max = 128
""")
    directory = tmp_path / "staging"
    result = runner_ops.render(path, directory)
    assert result["mode"] == mode
    for item in result["files"]:
        path_output = directory / item["path"]
        assert hashlib.sha256(path_output.read_bytes()).hexdigest() == item["sha256"]
        assert f"{path_output.stat().st_mode & 0o777:04o}" == item["mode"]
    maintain = (directory / "demo-maint.service").read_text()
    assert f"ExecStart=/usr/bin/false runner maintain --config {path} --apply --json\n" in maintain
    assert "NoNewPrivileges=yes\nUMask=0077\nKillMode=control-group\n" in maintain
    assert "SuccessExitStatus=75\n" in maintain
    assert "OnCalendar=*-*-* 00/2:00:00" in (directory / "demo-maint.timer").read_text()
    assert "ExecStart=/usr/bin/false daemon" in (
        directory / "demo-runner@build-1.service.d/instance.conf").read_text()
    assert "Restart=on-failure\nRestartSec=10\n" in (
        directory / "demo-runner@build-1.service.d/instance.conf").read_text()
    assert not (directory / "polkit").exists()
    if mode == "system":
        assert "User=nobody\nGroup=nogroup\nSlice=demo.slice\n" in maintain
        assert "SupplementaryGroups=operators" in maintain
        layout = json.loads((directory / "status-layout.json").read_text())
        assert [layout[key]["mode"] for key in ("parent", "directory", "file")] == ["0711", "2750", "0640"]
    else:
        assert "User=" not in maintain
        assert "enable_linger_if_needed" in result["warnings"]
    with pytest.raises(FileExistsError):
        runner_ops.render(path, directory)
    with pytest.raises(runner_ops.RunnerError, match="invalid_path"):
        runner_ops.render(path, Path("/etc/qatlib-wave1"))
    redirected = tmp_path / "redirected"
    redirected.symlink_to(directory, target_is_directory=True)
    with pytest.raises(OSError):
        runner_ops.render(path, redirected / "new")
    verify_units(directory / "demo-maint.service", directory / "demo-maint.timer", directory / "demo-runner@.service")


@LINUX
def test_render_production_service_settings_and_verify_instances(tmp_path, capsys):
    env_file = tmp_path / "runner.env"
    env_file.write_text("TOKEN=fixture-secret\n")
    scope_slice = r"system-qatlas\x2doq\x2drunner.slice"
    path = config(tmp_path / "ops.toml", extra=f"""
maintenance_unit_prefix = "demo-shadow"
scope_slice = {json.dumps(scope_slice)}
environment_file = "{env_file}"
restart = "always"
restart_sec = 10
kill_signal = "SIGINT"
timeout_stop_sec = "5min"
kill_mode = "mixed"
cpu_weight = 200
nice = 10
io_scheduling_class = "best-effort"
io_scheduling_priority = 7
{INSTANCE}
launcher_mode = "wrapper"
{INSTANCE.replace('build-1', 'build-2')}
environment_file = "/etc/demo-override.env"
restart = "on-failure"
restart_sec = 1
kill_signal = "SIGTERM"
timeout_stop_sec = 30
kill_mode = "control-group"
cpu_weight = 10000
nice = -20
io_scheduling_class = "idle"
io_scheduling_priority = 0
""")
    root = tmp_path / "root"
    output = root / "etc/systemd/system"
    output.parent.mkdir(mode=0o700, parents=True)
    installed = "/etc/qatlib/runner/demo.toml"
    assert main(["runner", "render", "--config", str(path), "--installed-config", installed,
                 "--output", str(output), "--json"]) == 0
    report = capsys.readouterr().out
    assert "fixture-secret" not in report
    assert scope_slice in {entry["path"] for entry in json.loads(report)["data"]["files"]}
    template = output / "demo-runner@.service"
    assert template.read_text().split("[Service]\n")[1].split("[Install]\n")[0] == (
        f"Slice={scope_slice}\nNoNewPrivileges=yes\nUMask=0077\n"
        "Restart=always\nRestartSec=10\nKillSignal=SIGINT\nTimeoutStopSec=5min\nKillMode=mixed\n"
        "CPUWeight=200\nNice=10\nIOSchedulingClass=best-effort\nIOSchedulingPriority=7\n"
        f"EnvironmentFile={env_file}\nExecStart=/usr/bin/false\nStandardOutput=null\nStandardError=null\n"
    )
    assert (output / "demo-runner@build-1.service.d/instance.conf").read_text() == (
        "[Service]\nWorkingDirectory=/var/lib/demo-runner\nExecStart=\nExecStart=/usr/bin/false\n"
    )
    assert (output / "demo-runner@build-2.service.d/instance.conf").read_text() == (
        "[Service]\nWorkingDirectory=/var/lib/demo-runner\nExecStart=\nExecStart=/usr/bin/false daemon\n"
        "EnvironmentFile=\nRestart=on-failure\nRestartSec=1\nKillSignal=SIGTERM\nTimeoutStopSec=30\n"
        "KillMode=control-group\nCPUWeight=10000\nNice=-20\nIOSchedulingClass=idle\nIOSchedulingPriority=0\n"
        "EnvironmentFile=/etc/demo-override.env\n"
    )
    service = output / "demo-shadow-maint.service"
    timer = output / "demo-shadow-maint.timer"
    maintain = service.read_text()
    assert f"ExecStart=/usr/bin/false runner maintain --config {installed} --apply --json\n" in maintain
    assert "NoNewPrivileges=yes\nUMask=0077\nKillMode=control-group\n" in maintain
    assert "EnvironmentFile=" not in maintain and "Restart=" not in maintain
    assert "Unit=demo-shadow-maint.service\n" in timer.read_text()
    assert not (output / "demo-maint.service").exists() and not (output / "demo-maint.timer").exists()
    # Isolate verification from the CI image's installed units and their diagnostics.
    target_dir = root / "usr/lib/systemd/system"
    target_dir.mkdir(parents=True)
    for target in ("basic", "default", "shutdown", "slices", "sysinit", "timers"):
        (target_dir / f"{target}.target").write_text(f"[Unit]\nDescription={target}\n")
    (root / "usr/bin").mkdir()
    shutil.copy2("/usr/bin/false", root / "usr/bin/false")
    verify_units(*(f"/etc/systemd/system/{unit.name}" for unit in (service, timer, output / scope_slice)),
                 f"{template}:demo-runner@build-1.service", f"{template}:demo-runner@build-2.service", root=root)


def test_non_linux_reports_unsupported_without_writes(tmp_path, monkeypatch, capsys):
    path = config(tmp_path.resolve() / "ops.toml")
    output = path.parent / "bundle"
    monkeypatch.setattr(runner_ops.sys, "platform", "win32")
    assert main(["runner", "render", "--config", str(path), "--output", str(output), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["data"]["reasons"] == ["unsupported_platform"]
    assert not output.exists()
    assert main(["runner", "maintain", "--config", str(path), "--apply", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["data"]["reasons"] == ["unsupported_platform"]


@LINUX
@pytest.mark.parametrize("maintenance_prefix", ["demo", "demo-shadow"])
def test_control_is_per_action_fixed_and_rejects_parameters(tmp_path, maintenance_prefix):
    path = config(tmp_path / "ops.toml", "system", """
[[instances]]
id = "heavy_1"
backend = "github"
class = "heavy"
state_dir = "/var/lib/demo-runner"
launcher = "/usr/bin/false"
[control]
enabled = true
group = "operators"
exec_dir = "/usr/local/libexec/runner-demo"
instances = ["heavy_1"]
verbs = ["start", "stop", "maintain"]
""")
    if maintenance_prefix != "demo":
        path.write_text(path.read_text().replace('unit_prefix = "demo"',
                        f'unit_prefix = "demo"\nmaintenance_unit_prefix = "{maintenance_prefix}"'))
    target = tmp_path / "stage"
    runner_ops.render(path, target)
    rules = next((target / "polkit").glob("*.rules")).read_text()
    policy = ElementTree.parse(next((target / "polkit").glob("*.policy")))
    assert "KEEP" not in rules and "manage-units" not in rules
    assert 'action.lookup("user") === "root"' in rules and 'subject.isInGroup("operators")' in rules
    assert rules.count("return polkit.Result.NO") == 3
    for action in policy.findall("action"):
        install_path = action.find("annotate").text
        assert f'action.id === "{action.get("id")}"' in rules
        assert f'action.lookup("program") === "{install_path}"' in rules
        script = target / "libexec" / Path(install_path).name
        if action.get("id").endswith(".maintain"):
            assert script.read_text().endswith(f"--job-mode=fail start {maintenance_prefix}-maint.service\n")
        else:
            assert re.search(r"--job-mode=fail (?:start|stop) demo-runner@heavy_1\.service\n\Z", script.read_text())
        assert subprocess.run([str(script), "another-tenant-runner@x.service"]).returncode == 64
        assert subprocess.run([str(script), "--job-mode=flush"]).returncode == 64
    path.write_text(path.read_text().replace('instances = ["heavy_1"]', 'instances = ["another-tenant"]'))
    with pytest.raises(runner_ops.RunnerError, match="^invalid_config$"):
        runner_ops.load_config(path)
