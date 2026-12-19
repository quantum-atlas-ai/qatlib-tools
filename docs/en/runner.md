# Self-Hosted Runners

This page attaches an Ubuntu or Debian host to a repository. Determine which code the host may execute before configuring its account, limits and labels.

Page cache, processes left after cancellation, deferred maintenance, and the Windows Job Object are indexed by symptom in [Runner troubleshooting](runner-troubleshooting.md). For co-located development + Runner sharing boundaries and kernel budget splitting, see [Cross-worktree resource governance and co-located reuse](resource-governance.md). Do not write `memory.reclaim` during deployment.

<a id="qatlib-runner"></a>

## Zero-sudo Runner operations with `qatlib runner` and versioned installs

Routine Runner maintenance does not require `sudo` logins, `sudoers NOPASSWD`, or cloning `qatlib-tools` inside every CI job:

1. **Pin a versioned read-only wheel prefix**: Install `qatlib-tools` once into an immutable prefix writable only by administrators (for example `/opt/qatlib/releases/<version>/venv/bin/qatlib`). Upgrade by creating a new version directory so in-flight jobs keep their existing paths intact.
2. **Use the four `qatlib runner` subcommands** for declarative staging, Runner-UID self-maintenance, zero-`sudo` health checks, and job preflight:

| Command | Identity & Purpose |
| --- | --- |
| `qatlib runner render --config FILE --output DIR [--installed-config PATH] [--json]` | Validates a declarative TOML deployment spec and stages reproducible systemd units (plus optional least-privilege control wrappers) into a brand-new `0700` directory, returning `mode`, `files[{path, sha256, mode}]`, and `warnings`. Pass `--installed-config` to embed the target host's installed TOML path in the maintenance unit. |
| `qatlib runner maintain --config FILE [--apply] [--json]` | Runs as the **Runner's own UID**: defaults to a read-only retention plan; `--apply` enforces bounded retention across `doc_index`, `checkpoints`, `tmp`, `lake_cache`, and `mirror` and atomically publishes a non-secret `status.json`. Returns exit `75` if a coordinated job or another maintainer holds the lock, preserving prior `last_success_at`. |
| `qatlib runner doctor --snapshot FILE [--max-age SEC] [--json]` | **Read-only, zero-`sudo`** consumer of `status.json` (default `--max-age` 14400 s): returns `state` (`healthy`, `degraded`, `blocked`, `stale`, `unavailable`), `age_s`, `snapshot`, and `reasons`. Exits `69` when missing, invalid, or stale, and `1` when `blocked`. |
| `qatlib runner preflight [--lane build\|lint] [--network] [--json]` | Runs inside a CI job to verify disk/inode watermarks and tools; `--network` probes anonymous HTTPS reachability without credentials. |

### Dual deployment modes and least-privilege control

`qatlib runner render` supports two host-neutral modes:

- **`mode = "user"` (workstation / single-user Runner)**: Emits `systemd --user` units with a private `0700` / `0600` status directory—no root required (enable `loginctl enable-linger` for unattended runs).
- **`mode = "system"` (multi-tenant dedicated service account)**: Requires non-root `runner_user`/`runner_group` and an `observer.group`, plus `status-layout.json` (`0711 root` parent, `2750 runner:observer` status dir, `0640 status.json`) so operators inspect health via `qatlib runner doctor` without `sudo`. `<prefix>-maint.service` sets `SuccessExitStatus=75` and runs every 2 hours by default via `<prefix>-maint.timer`.
- **Opt-in least-privilege control (off by default)**: Only when `[control] enabled = true` does `render` emit zero-argument wrapper scripts under `/usr/local/libexec` or `/opt` paired with Polkit rules hardcoding `/usr/bin/systemctl --system --no-ask-password --job-mode=fail <verb> <unit>`. Never use `sudoers NOPASSWD`, `chmod 777`, or raw Polkit `org.freedesktop.systemd1.manage-units` pass-through that leaves `--job-mode` unconstrained.
- **Production-compatible migration options**: Configs optionally accept top-level `maintenance_unit_prefix` (to stage parallel shadow maintenance units without clobbering existing timers; Polkit `maintain` actions follow that unit name), `--installed-config PATH` (separating staged review paths from installed host paths), validated systemd `\x2d`-escaped `scope_slice` names, optional `environment_file` path references (never reading secret contents), Gitea `launcher_mode = "wrapper" | "daemon-binary"` (matching existing `run` wrapper scripts), and bounded lifecycle/scheduling fields (`restart`, `restart_sec`, `kill_signal`, `timeout_stop_sec`, `kill_mode`, `cpu_weight`, `nice`, `io_scheduling_class`, `io_scheduling_priority`).

```toml
schema_version = 1
mode = "system"
tenant_id = "pub"
unit_prefix = "qatlas-pub"
qatlib_executable = "/opt/qatlib/releases/0.3.0/venv/bin/qatlib"
status_dir = "/var/lib/qatlib-runner-status/pub"
runner_user = "qatlas-ci-pub"
runner_group = "qatlas-ci-pub"
scope_slice = "qatlas-ci.slice"

[observer]
group = "qatlib-ops"

[maintenance]
interval_hours = 2
coordination = "managed" # observe | managed | drained
lane_root = "/var/lib/qatlas-ci/pub"
activity_lock = "/var/lib/qatlas-ci/pub/.activity.lock"
tmp = "/var/lib/qatlas-ci/pub/tmp"
lake_cache = "/var/lib/qatlas-ci/pub/lake-cache"

[control]
enabled = false # Enable explicitly with group/exec_dir/instances/verbs only if unprivileged control is needed
```

Rendered runner template units inject `QATLIB_RUNNER_ACTIVITY_LOCK` (and `QATLIB_RUNNER_TMP` when configured); managed `qatlib prepare/build/check/cache` calls (except `cache ready`) and `ci_phase` acquire a shared `flock` automatically so scheduled maintenance never races live jobs.

---

The sections below retain the `setup_runner.sh` bootstrap and registration walkthrough for Ubuntu/Debian hosts. The examples use lane `pub` and instance `builder-a`. A lane is `pub`, `dev`, or `secondary`. An instance name matches `[A-Za-z0-9][A-Za-z0-9._-]*`. The default root is `/data/qatlas-ci`, overridable with `QATLIB_CI_ROOT`. The default systemd directory is `/etc/systemd/system`, overridable with `QATLIB_SYSTEMD_DIR`. Replace `OWNER/REPO` with the target repository.

## 1. Confirm the controllers and the trust boundary

On Linux or WSL2:

```bash
stat -fc %T /sys/fs/cgroup
```

On success the output is `cgroup2fs`, and services are managed by systemd. Write down the memory ceilings of the container, the WSL virtual machine, and the physical host as three separate numbers. Register only repositories you are willing to compile on this machine. Do not attach unaudited external code to a high-privilege private runner.

## 2. Read `--help` from the pinned source

From the root of the `qatlib-tools` checkout you intend to run:

```bash
bash src/qatlib/env/setup_runner.sh --help
```

From a wheel install, locate the bundled script and read its help:

```bash
bash "$(python -c 'from pathlib import Path; from qatlib import env; print(Path(env.__file__).with_name("setup_runner.sh"))')" --help
```

The help lists `init`, `known-hosts`, and `register`. Both `init` and `register` run as root. Compare the paths and quotas with the script you pinned, then run it.

## 3. `init`: accounts and the shared slice, per lane

```bash
sudo bash src/qatlib/env/setup_runner.sh init
```

`QATLIB_LANES` selects the lanes. The default is `pub dev secondary`. Each lane receives:

- the service account and group `qatlas-ci-<lane>`, with home `$QATLIB_CI_ROOT/<lane>`
- that lane's `elan`, `venv`, `lake-cache`, `pkg-mirror`, and `runners/`
- a template unit `qatlas-<lane>-runner@.service` whose `User=` and `Group=` are `qatlas-ci-<lane>`

The same `init` writes the shared `qatlas-ci.slice`. The slice defaults are `MemoryHigh=90%` and `MemoryMax=95%`, overridable with `QATLIB_HOST_MEMORY_HIGH`, `QATLIB_HOST_MEMORY_MAX`, and `QATLIB_HOST_CPU_QUOTA`.

On success, `id qatlas-ci-pub` resolves, and `systemctl cat qatlas-ci.slice` shows those watermarks.

## 4. The account follows the lane; the directory and limits follow the instance

When `setup_runner.sh` writes the template unit, `User=` is the lane account. `src/qatlib/env/runner_config.py` places the instance directory at `base / lane / "runners" / instance`. Therefore:

| | Shared by every instance of one lane | Separate for each instance |
| --- | --- | --- |
| Identity | Service account `qatlas-ci-<lane>` | Registration name `qatlas-<lane>-<instance>`, and the registration token used for that registration |
| Directories | The toolchain, virtual environment, and package mirror under the lane root | `$QATLIB_CI_ROOT/<lane>/runners/<instance>/`, including that instance's `.env`, `resources.toml`, and work directory |
| systemd | Template `qatlas-<lane>-runner@.service` and the parent slice | Instance `qatlas-<lane>-runner@<instance>.service`, plus `qatlas-<lane>-runner@<instance>.service.d/resources.conf` |

Both instances of `pub` have `User=qatlas-ci-pub`. Their work directories and resource drop-ins differ.

## 5. `register`: one instance

On GitHub, an authenticated `gh` that may create a registration token can omit `--token`. The script requests a short-lived token. Otherwise pass the token, and do not commit it:

```bash
sudo bash src/qatlib/env/setup_runner.sh register pub builder-a \
  --url https://github.com/OWNER/REPO \
  --labels self-hosted,linux,x64 \
  --cpu-quota 200% \
  --memory-high 16G \
  --memory-max 20G
```

If `--labels` is omitted, a GitHub instance uses `self-hosted,linux,x64`. Gitea requires `--token`. Its default labels are `ubuntu-latest:host,self-hosted:host`, and any other label without a colon receives a `:host` suffix. A URL containing `github.com` registers with GitHub; any other URL registers with Gitea. `--forge github` or `--forge gitea` states the choice.

`register` always writes an instance drop-in. If you omit `--cpu-quota`, `--memory-high`, and `--memory-max`, that drop-in sets all three to `infinity` and overrides the same keys in the template unit. To keep one instance inside a smaller budget than the slice, pass the three options on this command.

On success, `systemctl is-active qatlas-pub-runner@builder-a.service` prints `active`. The repository's runner settings show the name `qatlas-pub-builder-a` and the labels you passed.

## 6. Match the labels to the workflow that should run here

<a id="ci-route"></a>

Linux jobs in CI and documentation workflows for private `quantum-atlas-ai/qatlib-tools-staging` require all four labels `self-hosted`, `Linux`, `X64`, and `qatlas-tools-staging`. This covers same-repository PRs, main, version tags and manual runs. Public repositories and fork PRs keep the hosted route. See [GitHub CI](github-ci.md) for the platform matrix.

The workflows pin the role. The diagnostic reads `QATLIB_TOOLS_TEST_RUNNERS` to help identify problems in older workflows. Older branches may still consume that variable. An unset value, a machine-specific label, a hosted label or malformed JSON cannot redirect the revised workflows. Check the actual labels on previously queued jobs.

### Check the queue from a workstation

Use Python 3.11 or newer and a `gh` version that supports `gh api --slurp`. Run these commands from a checkout with your existing `gh` login. The script only sends GET requests. It runs outside CI and never registers a runner, edits a variable or reschedules a job. Snapshots include runner IDs, labels, workflows and job information. Keep them within the repository's access boundary.

```bash
python3 scripts/check_ci_route.py
snapshot=$(mktemp)
python3 scripts/check_ci_route.py --snapshot > "$snapshot"
python3 scripts/check_ci_route.py --input "$snapshot" --queue-minutes 10
```

Queue time and active step time are separate. The diagnostic records a step number, start time and a fixed category, avoiding arbitrary command text. A checkout running for two minutes triggers `long-checkout` even when another runner is idle. Set `--checkout-minutes` to change the warning threshold. Older snapshots lack this timing and remain usable for route and queue checks. The warning alone cannot identify a network issue, disk contention or workspace cleanup.

For the four jobs routed by the Linux role, only the checkout step sets the Git HTTP low-speed limits. A transfer below one byte per second for 45 seconds can end in time for checkout to retry. The entire checkout step has a five-minute limit. This leaves machine proxy settings, global Git configuration, cache handling, test commands and pool membership unchanged.

| Exit | Meaning | Action |
| --- | --- | --- |
| 0 | `healthy`, no observed issues | The private role has at least two online runners and one idle. Check that they use independent hosts. |
| 1 | `degraded`, a single runner, saturation, legacy configuration drift or a long wait | Inspect `risks`, requested labels and active jobs. |
| 2 | `blocked`, no eligible runner, all matches offline or an unexpected self-hosted job | Verify role labels, runner group access and service health. |
| 3 | `unknown`, incomplete inputs or required API evidence | Inspect `incomplete` or obtain a snapshot from an authorized maintainer. |

A successful `--snapshot` capture exits 0. Run the diagnostic to assess health. It inspects the latest attempts of queued and in-progress runs. The estimate uses the queued job's creation time and warns after ten minutes by default. Approvals and downstream jobs that have not yet been created do not count as runner contention. Missing required permissions and incomplete pages prevent a healthy verdict. An unreadable variable only marks the legacy setting unknown.

GitHub requires Administration read access to [list repository runners](https://docs.github.com/en/rest/actions/self-hosted-runners#list-self-hosted-runners-for-a-repository), Variables read access to [check the variable](https://docs.github.com/en/rest/actions/variables#get-a-repository-variable) and Actions read access to [list jobs](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run). CI needs no additional `GITHUB_TOKEN` permissions.

[GitHub routing](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#routing-precedence-for-self-hosted-runners) allows unmatched jobs to wait up to 24 hours. A job cannot check itself before assignment. Its execution timeout does not shorten that wait. Register a second runner on an authorized independent host with the same role and verify resource limits. This design reports outages and keeps private jobs on self-hosted runners. After recovery, verify the waiting job and the current PR commit.

## 7. Read the effective limits back

```bash
systemctl show qatlas-pub-runner@builder-a.service \
  -p User -p Group -p WorkingDirectory -p Slice \
  -p ControlGroup -p CPUQuota \
  -p EffectiveMemoryHigh -p EffectiveMemoryMax -p KillMode
```

Check:

- `User` and `Group` are `qatlas-ci-pub`
- `WorkingDirectory` is that instance directory
- `Slice` is `qatlas-ci.slice`
- `EffectiveMemoryHigh` and `EffectiveMemoryMax` equal the values passed to `register`
- `KillMode` is `control-group`. It sweeps the unit when the whole service stops. Cancelling one job in the web UI does not stop the service

Also read the drop-in `qatlas-pub-runner@builder-a.service.d/resources.conf` and the live `memory.current` in that instance's cgroup directory.

## 8. Verify the status snapshot and service-account environment

When self-maintenance and `status.json` are enabled, verify Runner health first **without `sudo`** from an observer-group account:

```bash
qatlib runner doctor --snapshot /var/lib/qatlib-runner-status/pub/status.json --json
```

To inspect a concrete Lean project's toolchain, resource ceilings, and shared-pool leases under the lane's service account, load the instance `.env` and pass `-C` explicitly to the Lean project root (never substitute root's shell or omit `-C` outside a project root):

```bash
runuser -u qatlas-ci-pub -- bash -c 'set -a && . /data/qatlas-ci/pub/runners/builder-a/.env && set +a && qatlib doctor -C /path/to/lean-project --json'
```

If `QATLIB_CI_ROOT` is different, use the path from `systemctl show -p EnvironmentFiles`. On success, the command prints read-only JSON without preparing dependencies or acquiring a lease; inspect `data.host_capability`, `data.config.resources.limits`, `data.config.paths`, `data.pool`, and `data.resource_summary` (volume watermarks, cache reuse flags, and pool budgets).

On Linux, a heavy build prefers a systemd user transient scope with hard memory and CPU limits. If the command has to stay in an outer cgroup, the backend requires a finite `memory.max`, an explicit CPU quota, and real headroom on every visible ancestor. `memory.high` alone, or a CPU affinity mask alone, is not that check.

## 9. Four drills

Before accepting production jobs, run a task that spawns several levels of child processes through each of these: a normal exit, a cancellation from the web UI, a per-module timeout, and a whole-stage timeout. After each one, look at:

- whether any `lake` or `lean` from that job's cgroup is still in the process table
- `memory.events` for that cgroup
- `qatlib doctor --json`, run as the account from step 8, confirming `pool.leases` is empty
- the job conclusion, which should be the drill you just ran

The instance is accepted when all four leave a clean machine. If memory stays high, or a process remains after cancellation, open [Runner troubleshooting](runner-troubleshooting.md) for that symptom. Do not fold a reclaim into the deploy commands.

<a id="note-memory"></a>

## Accounted memory stays high

When the host still looks to have free memory, no high-RSS compiler is running, and new jobs wait for admission, read [cgroup memory accounting](runner-troubleshooting.md#note-memory). Hard admission uses `high` or `max` minus `current` on each visible ancestor. It does not treat `inactive_file` as quota that can be released immediately.

<a id="note-cancellation"></a>

## A process remains after the job is cancelled

When the web UI already shows a cancellation, the service is still online, and a compiler process has `PPID=1`, read [Job cancellation and subprocess cleanup](runner-troubleshooting.md#note-cancellation). `PPID=1` means the parent is gone. Cancelling one job does not stop the long-running service, so that cancellation does not sweep the unit through the service's `KillMode=control-group`.

<a id="windows-job-object"></a>

## Windows Job Object

See [Windows PowerShell installation](install.md#windows-powershell) for first installation, long paths, and UTF-8 settings.

In Windows managed mode, the supervisor starts a bootstrap child that waits for release, assigns it to a [Windows Job Object](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects) with a CPU limit, a memory ceiling, and `KILL_ON_JOB_CLOSE`, and releases the real command only after both the assignment and the limits succeed. If either step fails, the supervisor refuses to start and does not fall back to an unconfined run. After a normal exit, a cancellation, or a timeout, the supervisor closes the Job handle and the kernel reclaims the processes in the job. Per-module timeouts stay with the user-space watcher. Enabling the mode and the filesystem requirements are in the [Windows section of the build guide](build.md#windows). How to correlate process identity after a cancellation is in the [same section of the troubleshooting page](runner-troubleshooting.md#windows-job-object).

<a id="runner"></a>

## Deployment order

1. `stat -fc %T /sys/fs/cgroup` prints `cgroup2fs`, and you have written down which repositories this machine may run.
2. Read `setup_runner.sh --help` from the pinned source.
3. As root, run `init` and confirm the lane account `qatlas-ci-<lane>` and `qatlas-ci.slice`.
4. As root, run `register <lane> <instance>` with labels and that instance's CPU and memory limits.
5. Read back `User`, `WorkingDirectory`, `Slice`, and `EffectiveMemoryMax` with `systemctl show`.
6. Verify the zero-`sudo` snapshot with `qatlib runner doctor --snapshot <status.json> --json`, and as the lane's service account run `qatlib doctor -C <project> --json` to inspect `config.resources.limits`, `pool`, and `resource_summary`.
7. Finish a normal exit, a cancellation, a per-module timeout, and a whole-stage timeout. Anything left over goes to [troubleshooting](runner-troubleshooting.md).
