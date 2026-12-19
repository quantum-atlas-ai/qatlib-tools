# Self-Hosted Runner Operations and Co-Located Resource Governance

Use this reference when inspecting or maintaining a self-hosted Runner with `qatlib runner`, staging systemd deployment units, running job preflight checks, or sharing one host between interactive development and CI Runners.

## 1. Zero-sudo Runner status inspection

Never use `sudo` or interactive shell login into the Runner account just to check Runner health. Read the Runner's bounded, non-secret `status.json` snapshot directly:

```bash
qatlib runner doctor --snapshot /var/lib/qatlib-runner-status/<tenant>/status.json --json
qatlib runner doctor --snapshot /var/lib/qatlib-runner-status/<tenant>/status.json --max-age 14400 --json
```

- Returns `data.schema_version = 1` with `state` (`healthy`, `degraded`, `blocked`, `stale`, `unavailable`), `age_s`, `snapshot`, and `reasons`.
- Exit `0` for `healthy` / `degraded`, exit `1` for `blocked`, and exit `69` when the snapshot is missing, invalid, or older than `--max-age`.
- For project-level workspace health (toolchain, resolved `qatlib.toml`, pool leases, volume watermarks, and Lake cache reuse flags), run `qatlib doctor -C <project> --json` and inspect `data.config.resources.limits`, `data.config.paths`, `data.pool`, and `data.resource_summary`.

## 2. Runner-UID self-maintenance (`qatlib runner maintain`)

Maintenance runs as the **Runner's own UID** (typically every 2 hours via `<prefix>-maint.timer` with `SuccessExitStatus=75`):

```bash
# Default: read-only retention plan (zero filesystem mutations)
qatlib runner maintain --config /etc/qatlib-runner/<tenant>.toml --json

# Apply bounded retention and publish atomic non-secret status.json
qatlib runner maintain --config /etc/qatlib-runner/<tenant>.toml --apply --json
```

- Write maintenance requires `coordination = "managed"` or `"drained"` in `[maintenance]`; the default `"observe"` mode records space and status without moving or deleting files.
- Active managed jobs hold a shared `flock` on `QATLIB_RUNNER_ACTIVITY_LOCK` (automatically acquired by `qatlib prepare/build/check/cache` and `ci_phase`). When a job or another maintainer holds the lock, `maintain` defers with exit **`75`** (`active_job` / `maintenance_busy`) and preserves the prior `last_success_at`.
- Moving expired items to **same-volume Trash** does not immediately free physical filesystem blocks; compare `space_before` / `space_after` separately from `trash_moved_bytes_estimate`.

## 3. Declarative unit staging (`qatlib runner render`)

Generate reproducible systemd unit files into a fresh `0700` directory before installing them:

```bash
qatlib runner render --config /path/to/runner.toml --output /tmp/runner-stage [--installed-config /etc/qatlib/runner/tenant.toml] --json
```

- **`mode = "user"`**: Single-user or workstation runner managed under `systemd --user` (`0700`/`0600` private status directory; enable linger if unattended).
- **`mode = "system"`**: Multi-tenant dedicated service account (`runner_user`/`runner_group` must not be `root`) with `observer.group` read-only status sharing (`status-layout.json`: parent `0711 root`, status dir `2750 runner:observer`, `status.json` `0640`).
- **Migrating existing hosts without clobbering live units**: Set top-level `maintenance_unit_prefix` to render parallel shadow maintenance timers (Polkit `maintain` actions follow that prefix), pass `--installed-config` for the host's installed TOML path, use validated `\x2d`-escaped `scope_slice` names when adopting existing slices, pass `environment_file` references (path only), set `launcher_mode = "wrapper"` for Gitea `run` wrapper scripts, and keep bounded lifecycle overrides (`restart`, `kill_signal`, `timeout_stop_sec`, `kill_mode`, etc.) explicit.
- **Least-privilege control boundary**: Leave `[control] enabled = false` unless unprivileged operators must trigger start/stop/restart/maintain. When enabled, `render` emits zero-argument wrapper scripts under `/usr/local/libexec` or `/opt` paired with exact Polkit rules hardcoding `/usr/bin/systemctl --system --no-ask-password --job-mode=fail <verb> <unit>`. Never use `sudoers NOPASSWD`, `chmod 777`, or raw Polkit `org.freedesktop.systemd1.manage-units` pass-through.

## 4. Job preflight and versioned wheel deployment

- Run `qatlib runner preflight --lane build --workspace "$PWD" --cache-dir "$LAKE_CACHE_DIR" --json` at job start to check disk/inode watermarks and tools (add `--network` for anonymous HTTPS reachability probes without credentials).
- Install `qatlib-tools` into a versioned read-only prefix (such as `/opt/qatlib/releases/<version>/venv/bin/qatlib`) rather than cloning `qatlib-tools` on every CI job. Roll forward by installing a new directory so in-flight jobs keep their existing interpreter and binary paths intact.

## 5. Co-located development and Runner boundaries

When interactive development and a self-hosted Runner share one host:

- **Kernel ceilings first**: Split physical RAM across sibling systemd slices so `CI ceiling + dev ceiling + host reserve <= physical RAM`. Verify the actual `/proc/<pid>/cgroup` of compiler processes so system Runner jobs do not silently enter `user-<uid>.slice`.
- **Watch for split pool ledgers**: `qatlib` resolves its pool ledger by path (`QATLIB_HOME/state/pool`, `XDG_STATE_HOME`/`XDG_CACHE_HOME`, or legacy `~/.cache/qatlib-env/pool`). Even under the **same UID**, giving a Runner its own `XDG_CACHE_HOME` creates a second blind ledger—do not assign full host budgets to both sides unless they share one ledger or sit inside disjoint cgroup ceilings.
- **Cross-UID cache separation**: Never point two different UIDs at one writable `LAKE_CACHE_DIR` (`prepare` checks writability, locks open `a+b`, and Linux `protected_hardlinks=1` blocks cross-UID hardlinks). Keep native caches per UID; when cross-UID dependency reuse is needed on a CoW-capable local volume, use `QATLIB_LOCKED_PACKAGE_POOL` with `EXPORT=1` on the publisher, `READ_ONLY=1` on consumers, matching `QATLIB_LOCKED_PACKAGE_POOL_TRUST_DOMAIN`, and `0755` ancestor directories (see `references/cache-ops.md`).
- **Forbidden shortcuts**: Never write host-wide `/proc/sys/vm/drop_caches`, never put automatic `memory.reclaim` on the job hot path, and never subtract `inactive_file` from cgroup headroom.
