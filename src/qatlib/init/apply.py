"""Commit an init plan with exclusive publication and bounded rollback."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from uuid import uuid4

from qatlib._atomic import install_directory as _install_directory

from .plan import LOCK, InitConflict, build_plan, identity, input_file, lstat


def _stage_files(plan, staged):
    for name, content in plan.writes.items():
        with (staged / name).open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())


def _revalidate(plan, *, own_lock=False):
    try:
        latest = build_plan(plan.target, name=plan.intended_name, preset=plan.requested_preset,
                            prepare=plan.prepare, own_lock=own_lock)
    except (ValueError, OSError) as error:
        raise InitConflict("target_changed", f"init target changed after planning: {error}") from error
    if latest != plan:
        raise InitConflict("target_changed", "init target or its inputs changed after planning")


def _same_directory(plan):
    return (identity(lstat(plan.target)) == plan.target_identity
            and identity(lstat(plan.target.parent)) == plan.parent_identity)


def _rollback(plan, staged, attempted, report, records):
    remaining = []
    for name in reversed(attempted):
        target = plan.target / name
        try:
            if not _same_directory(plan):
                remaining.append(name)
                continue
            owned = identity((staged / name).stat())
            if identity(lstat(target)) != owned:
                continue
            if input_file(target) == (owned, plan.writes[name]):
                target.unlink()
            else:
                remaining.append(name)
        except (OSError, ValueError):
            remaining.append(name)
    if remaining:
        receipt = {"status": "recovery_required", "plan_digest": report["plan_digest"],
                   "paths": [str(plan.target / name) for name in reversed(remaining)]}
        report["recovery"] = receipt
        report["writes"].extend(records[name] for name in reversed(remaining))
        if _same_directory(plan):
            recovery = plan.target / f".qatlib-init-recovery-{uuid4().hex}.json"
            try:
                source = staged / "recovery.json"
                source.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
                os.link(source, recovery)
                receipt["receipt_file"] = str(recovery)
                report["writes"].append({"path": str(recovery), "actor": "qatlib",
                                         "purpose": "record incomplete rollback", "operation": "create"})
            except OSError as error:
                receipt["receipt_error"] = str(error)


def apply(plan, report):
    """Recheck plan inputs and record files that reached their commit point."""
    if not plan.writes:
        if plan.prepare:
            _revalidate(plan)
        return
    records = dict(zip(plan.writes, report["planned_writes"]))
    if plan.target_identity is None:
        with tempfile.TemporaryDirectory(prefix=".qatlib-init-", dir=plan.target.parent) as temporary:
            staged = Path(temporary)
            staged_identity = identity(staged.stat())
            _stage_files(plan, staged)
            _revalidate(plan)
            try:
                _install_directory(staged, plan.target)
            except FileExistsError as error:
                raise InitConflict("target_changed", f"target already exists: {plan.target}") from error
            finally:
                if identity(lstat(plan.target)) == staged_identity:
                    report["writes"].extend(records.values())
        return

    if not _same_directory(plan):
        raise InitConflict("target_changed", "init target changed after planning")
    lock = plan.target / LOCK
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError as error:
        raise InitConflict("init_busy", f"another init holds {lock}") from error
    lock_identity = identity(lock.stat())
    try:
        with tempfile.TemporaryDirectory(dir=lock) as temporary:
            staged = Path(temporary)
            _stage_files(plan, staged)
            _revalidate(plan, own_lock=True)
            attempted = []
            try:
                for name in plan.writes:
                    if not _same_directory(plan) or identity(lstat(lock)) != lock_identity:
                        raise InitConflict("target_changed", "init target changed during installation")
                    attempted.append(name)
                    os.link(staged / name, plan.target / name)
            except BaseException:
                _rollback(plan, staged, attempted, report, records)
                raise
            report["writes"].extend(records.values())
    finally:
        if identity(lstat(lock)) == lock_identity:
            lock.rmdir()
