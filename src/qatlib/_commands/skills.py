"""Inspect and maintain versioned copies of the bundled Skills."""

from contextlib import contextmanager, ExitStack
import ctypes
import errno
import os
from pathlib import Path
import re
import stat
import sys
from uuid import uuid4

from qatlib import _skill_catalog as resources
from qatlib._commands.result import UsageError
from qatlib.env import trash
from qatlib.env.file_lock import locked_file


CONTROL = ".qatlib-skills"
TRANSACTION = re.compile(r"t-[0-9a-f]{12}")
PROJECT_MARKERS = (".git", "lean-toolchain", "lakefile.toml", "lakefile.lean")
WRITE_ERRORS = (OSError, ValueError, trash.TrashError)


def register(commands):
    skills = commands.add_parser("skills", help="read, install or maintain bundled agent Skills")
    actions = skills.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("list", "list bundled Skills"),
        ("get", "read the Skill or a bundled reference"),
        ("path", "locate a bundled Skill on disk"),
        ("installed", "inspect Skills in the selected installation root"),
        ("install", "install missing Skills"),
        ("update", "upgrade verified managed Skills and retain their previous versions"),
        ("uninstall", "move verified managed Skills to the system Trash"),
    ):
        parser = actions.add_parser(name, help=help_text)
        parser.add_argument("--json", action="store_true", help="emit a JSON report")
        if name in {"get", "path"}:
            parser.add_argument("name", metavar="NAME")
        if name == "get":
            view = parser.add_mutually_exclusive_group()
            view.add_argument("--references", action="store_true", help="list bundled reference paths")
            view.add_argument("--reference", metavar="RELPATH", help="print one bundled reference")
        if name in {"installed", "install", "update", "uninstall"}:
            root = parser.add_mutually_exclusive_group()
            root.add_argument("-C", "--project", type=Path, metavar="PROJECT", help="project root (default: cwd)")
            root.add_argument("--dir", type=Path, metavar="DIR", help="use an explicit Skill installation root")
        if name in {"install", "update", "uninstall"}:
            parser.add_argument("names", metavar="NAME", nargs="*")
            parser.add_argument("--all", action="store_true", help="select all eligible Skills")
            parser.add_argument("--dry-run", action="store_true", help="inspect and plan without writing")


def _require(catalog, name):
    if not resources.valid_name(name) or name not in catalog.entries:
        raise UsageError(f"unknown Skill: {name}")


def path_result(catalog, name):
    _require(catalog, name)
    path = catalog.path(name)
    return {"name": name, "path": str(path), "skill_dir": str(path.parent), "source": catalog.source,
            "package_version": catalog.package_version}, lambda: print(path)


def _get(args, catalog, data):
    _require(catalog, args.name)
    entry = catalog.entries[args.name]
    references = [row["path"] for row in entry["files"] if row["path"] != "SKILL.md"]
    data["name"] = args.name
    if args.references:
        return {**data, "references": references}, lambda: print(*references, sep="\n", end="\n" if references else "")
    relative = "SKILL.md"
    if args.reference is not None:
        relative = args.reference
        if "/" not in relative:
            relative = f"references/{relative}"
            if not relative.endswith(".md"):
                relative += ".md"
        if relative not in references:
            raise UsageError(f"unknown reference for {args.name}: {args.reference}")
    content = catalog.read(args.name, relative)

    def print_content():
        if hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(content)
        else:
            print(content.decode("utf-8"), end="")

    return {**data, "path": relative, "content": content.decode("utf-8")}, print_content


def _check_directories(path):
    for component in (*reversed(path.parents), path):
        try:
            resources.regular(component, directory=True)
        except FileNotFoundError:
            return False
        except ValueError as error:
            raise resources.SkillError("unsafe_root", f"{error}; specify the physical directory") from error
    return True


def _root(args):
    path = (args.dir or args.project or Path.cwd()).expanduser().absolute()
    if not path.is_absolute() or (os.name == "nt" and (
        path.anchor.startswith(("\\\\?\\", "\\\\.\\"))
        or any(part != ".." and (part.endswith((".", " ")) or ":" in part) for part in path.parts[1:])
    )):
        raise UsageError(f"use an unambiguous directory path: {path}")
    if ".." in path.parts:
        supplied = path
        path = Path(supplied.anchor)
        for part in supplied.parts[1:]:
            if part == "..":
                if not _check_directories(path):
                    raise UsageError(f"cannot traverse an absent directory: {path}")
                path = path.parent
            else:
                path /= part
    exists = _check_directories(path)
    if args.dir is not None:
        return path, "explicit"
    if not exists or not any(_project_marker(path, marker) for marker in PROJECT_MARKERS):
        raise UsageError(f"select a Git or Lean project root with -C, or specify --dir: {path}")
    root = path / ".agents" / "skills"
    _check_directories(root)
    return root, "project"


def _project_marker(project, marker):
    try:
        info = (project / marker).lstat()
    except FileNotFoundError:
        return False
    return not resources.redirected(info) and (
        stat.S_ISREG(info.st_mode) or marker == ".git" and stat.S_ISDIR(info.st_mode)
    )


def _read_regular(path):
    with _directory(path.parent) as directory:
        before = resources.regular(path)
        if before.st_nlink != 1:
            raise ValueError(f"linked file: {path}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path.name if directory is not None else path, flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(before, opened) or not stat.S_ISREG(opened.st_mode):
                raise ValueError(f"file changed during inspection: {path}")
            content = stream.read()
            after = resources.regular(path)
            if (not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_ctime_ns != after.st_ctime_ns or before.st_size != after.st_size):
                raise ValueError(f"file changed during inspection: {path}")
    return content


def _manifest_at(path, name):
    return resources.validate_manifest(resources.decode_json(_read_regular(path / resources.MANIFEST)), name)


def _verify_tree(path, manifest):
    before = resources.regular(path, directory=True)
    expected = [row["path"] for row in manifest["files"]]
    if resources.inventory_paths(path, managed=True) != expected:
        raise ValueError(f"unexpected or missing Skill files: {path}")
    for entry in manifest["files"]:
        relative = entry["path"]
        if entry != resources.file_record(relative, _read_regular(path / relative)):
            raise ValueError(f"locally modified file: {path / relative}")
    after = resources.regular(path, directory=True)
    if not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns:
        raise ValueError(f"Skill directory changed during inspection: {path}")


def _check_copy(path, name, expected):
    resources.regular(path, directory=True)
    if _manifest_at(path, name) != expected:
        raise ValueError(f"managed manifest changed: {path}")
    _verify_tree(path, expected)


def _installed_state(manifest, catalog, bundled):
    if not bundled:
        return "managed_retired"
    installed, current = manifest["version_order"], catalog.version_order
    if manifest["package_version"] == catalog.package_version or (installed is not None and installed == current):
        return "managed_current"
    if installed is None or current is None:
        return "managed_unknown"
    return "managed_older" if installed < current else "managed_newer"


def _note(item, category, message):
    item["diagnostics"].append({"category": category, "message": message})


def _alias(name):
    return name.rstrip(". ").casefold()


def _entries(root):
    entries = {}
    if _check_directories(root):
        for path in sorted(root.iterdir()):
            if not path.name.startswith("."):
                entries.setdefault(_alias(path.name), []).append(path)
    return entries


def _observe(root, name, entries, catalog):
    matches = entries.get(_alias(name), [])
    bundled = catalog.entries.get(name)
    item = {"name": name, "path": str(root / name), "installed_version": None, "installed_bundle_sha256": None,
            "bundled_version": catalog.package_version if bundled else None, "bundle_matches": None,
            "state": "absent", "operation": None, "outcome": "observed", "diagnostics": []}
    if not matches:
        return item, None
    if len(matches) != 1 or matches[0].name != name:
        item["state"] = "invalid"
        _note(item, "name_collision", "conflicting on-disk names: " + ", ".join(str(path) for path in matches))
        return item, None
    path = matches[0]
    try:
        info = path.lstat()
        if resources.redirected(info) or not stat.S_ISDIR(info.st_mode) or not resources.valid_name(name):
            item["state"] = "unmanaged"
            _note(item, "unmanaged", f"expected a regular Skill directory: {path}")
            return item, None
        try:
            manifest = _manifest_at(path, name)
        except FileNotFoundError:
            item["state"] = "unmanaged"
            if bundled:
                try:
                    _verify_tree(path, catalog.manifest(name))
                except (OSError, ValueError):
                    pass
                else:
                    _note(item, "unmanaged_identical", f"identical files without a managed manifest: {path}")
            return item, None
    except (OSError, ValueError) as error:
        item["state"] = "invalid"
        _note(item, "invalid_manifest", str(error))
        return item, None
    item["installed_version"] = manifest["package_version"]
    try:
        _verify_tree(path, manifest)
    except (OSError, ValueError) as error:
        item["state"] = "modified"
        _note(item, "modified", str(error))
        return item, None
    item["state"] = _installed_state(manifest, catalog, bundled)
    item["installed_bundle_sha256"] = manifest["bundle_sha256"]
    item["bundle_matches"] = manifest["bundle_sha256"] == bundled["bundle_sha256"] if bundled else None
    return item, manifest


def _observations(root, catalog):
    entries = _entries(root)
    return [_observe(root, key if key in catalog.entries else paths[0].name, entries, catalog)
            for key, paths in sorted(entries.items())]


def _selection(args, catalog, root):
    if bool(args.names) == args.all:
        raise UsageError("select one or more Skill names or --all")
    if args.all:
        if args.action == "install":
            return list(catalog.entries)
        return [item["name"] for item, managed in _observations(root, catalog)
                if managed and (args.action == "uninstall" or item["name"] in catalog.entries)]
    for name in args.names:
        if not resources.valid_name(name):
            raise UsageError(f"invalid Skill name: {name}")
        if args.action != "uninstall":
            _require(catalog, name)
    return sorted(set(args.names))


def _decision(item, action, manifest):
    state = item["state"]
    if state == "absent":
        if action == "install":
            return "planned"
        if action == "uninstall":
            return "unchanged"
        _note(item, "not_installed", "install this Skill before updating it")
    elif manifest is None:
        if not item["diagnostics"]:
            _note(item, state, "this Skill does not have a qatlib-managed manifest")
    elif action == "uninstall":
        return "planned"
    elif item["bundle_matches"]:
        return "unchanged"
    elif action == "install":
        _note(item, "already_installed", "a different managed version is installed; use qatlib skills update")
    elif state == "managed_older":
        return "planned"
    else:
        _note(item, "downgrade_or_unknown", "installed version is newer or cannot be ordered before the bundled version")
    return "blocked"


def _plan(args, catalog, root):
    names = _selection(args, catalog, root)
    entries = _entries(root)
    plan = []
    for name in names:
        item, previous = _observe(root, name, entries, catalog)
        item.update(operation=args.action, outcome=_decision(item, args.action, previous))
        plan.append((item, previous))
    return plan


@contextmanager
def _posix_directory(path, *, create=False, writes=None):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        current = Path(path.anchor)
        for part in path.parts[1:]:
            current /= part
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    _write(writes, "mkdir", current)
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _directory(path, *, create=False, writes=None):
    if os.name != "nt":
        with _posix_directory(path, create=create, writes=writes) as fd:
            yield fd
        return
    from qatlib.env.backends.windows_paths import locked_directory

    with ExitStack() as guards:
        if create:
            for component in (*reversed(path.parents), path):
                if not component.exists():
                    try:
                        component.mkdir()
                    except FileExistsError:
                        pass
                    else:
                        _write(writes, "mkdir", component)
                guards.enter_context(locked_directory(component))
        else:
            guards.enter_context(locked_directory(path))
        yield None


def _move(source, target):
    """Rename within the checked volume without replacing any destination."""
    with _directory(source.parent) as left, _directory(target.parent) as right:
        if os.name == "nt":
            os.rename(source, target)  # Windows rename fails if the destination exists.
            return
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux"):
            rename, flag = getattr(libc, "renameat2", None), 1  # RENAME_NOREPLACE
        elif sys.platform == "darwin":
            rename, flag = getattr(libc, "renameatx_np", None), 4  # RENAME_EXCL
        else:
            rename, flag = None, 0
        if rename is None:
            raise resources.SkillError("unsupported_volume", "exclusive rename is unavailable on this platform")
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(left, os.fsencode(source.name), right, os.fsencode(target.name), flag):
            error = ctypes.get_errno()
            if error in {errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}:
                raise resources.SkillError("unsupported_volume", f"exclusive rename failed for {target}: {os.strerror(error)}")
            raise OSError(error, os.strerror(error), str(target))


def _write(writes, operation, path):
    writes.append({"operation": operation, "path": str(path)})


def _write_file(path, content):
    with _directory(path.parent) as directory:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        fd = os.open(path.name if directory is not None else path, flags, 0o644, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())


def _mkdir(path, *, mode=0o755):
    with _directory(path.parent) as directory:
        os.mkdir(path.name if directory is not None else path, mode, dir_fd=directory)


def _control(root):
    state = root / CONTROL
    if _check_directories(state) and state.stat().st_dev != root.stat().st_dev:
        raise resources.SkillError("unsupported_volume", f"transaction storage must be on the same volume: {state}")
    return state


def _exists(path):
    return os.path.lexists(path)


def _pending(state):
    if not _check_directories(state):
        return []
    result = []
    for directory in sorted(state.iterdir()):
        if not TRANSACTION.fullmatch(directory.name):
            continue
        resources.regular(directory, directory=True)
        if _exists(directory / "pending.json"):
            result.append(directory)
        elif _exists(directory / "previous") and not _exists(directory / "done.json"):
            raise resources.SkillError("recovery_required", f"missing transaction record: {directory}")
    return result


def _transaction(directory, root):
    entry = resources.decode_json(_read_regular(directory / "pending.json"))
    if (not isinstance(entry, dict) or entry.keys() != {"name", "operation", "previous", "next"}
            or not resources.valid_name(entry["name"]) or entry["operation"] not in {"install", "update", "uninstall"}):
        raise ValueError(f"invalid pending transaction: {directory}")
    name, operation = entry["name"], entry["operation"]
    for key, needed in (("previous", operation != "install"), ("next", operation != "uninstall")):
        if needed:
            resources.validate_manifest(entry[key], name)
        elif entry[key] is not None:
            raise ValueError(f"invalid pending transaction: {directory}")
    return root / name, entry


def _finish(directory):
    _move(directory / "pending.json", directory / "done.json")


def _restore(previous, target):
    if _entries(target.parent).get(_alias(target.name)):
        raise ValueError(f"cannot restore over the occupied destination: {target}; preserved {previous}")
    _move(previous, target)


def _recover(directory, root, writes):
    target, entry = _transaction(directory, root)
    staged, previous = directory / "new", directory / "previous"
    operation = entry["operation"]
    if _exists(previous):
        _check_copy(previous, target.name, entry["previous"])
        if not _exists(target):
            _restore(previous, target)
            _write(writes, "restore", target)
        elif operation == "update" and not _exists(staged):
            _check_copy(target, target.name, entry["next"])
        else:
            raise ValueError(f"cannot restore over the occupied destination: {target}; preserved {previous}")
    elif operation == "install" and not _exists(staged):
        _check_copy(target, target.name, entry["next"])
    elif operation == "update" and not _exists(staged):
        raise ValueError(f"the previous Skill and staged replacement are both missing: {directory}")
    _finish(directory)
    _write(writes, "recover_transaction", directory)


@contextmanager
def _locked_root(root, state, writes):
    with _directory(root, create=True, writes=writes), _directory(state, create=True, writes=writes):
        _control(root)
        lock = state / "lock"
        if not _exists(lock):
            try:
                _write_file(lock, b"")
                _write(writes, "create_lock", lock)
            except FileExistsError:
                pass
        if resources.regular(lock).st_nlink != 1:
            raise ValueError(f"linked Skill lock: {lock}")
        with ExitStack() as held:
            try:
                held.enter_context(locked_file(lock, blocking=False))
            except BlockingIOError as error:
                raise resources.SkillError("lock_busy", f"another process holds the Skill lock: {lock}") from error
            yield


def _stage(target, args, catalog, previous, state, writes):
    directory = state / f"t-{uuid4().hex[:12]}"
    _mkdir(directory, mode=0o700)
    _write(writes, "create_transaction", directory)
    new = catalog.manifest(target.name) if args.action != "uninstall" else None
    if new:
        staged = directory / "new"
        _mkdir(staged)
        if any(entry["path"].startswith("references/") for entry in new["files"]):
            _mkdir(staged / "references")
        for entry in new["files"]:
            path = staged / entry["path"]
            _write_file(path, catalog.read(target.name, entry["path"]))
        _write_file(staged / resources.MANIFEST, resources.canonical_json(new) + b"\n")
        _check_copy(staged, target.name, new)
    record = {"name": target.name, "operation": args.action, "previous": previous, "next": new}
    _write_file(directory / "record.json", resources.canonical_json(record))
    _move(directory / "record.json", directory / "pending.json")
    return directory


def _apply(item, previous, args, catalog, root, state, writes):
    target = Path(item["path"])
    directory = _stage(target, args, catalog, previous, state, writes)
    backup = directory / "previous"
    try:
        fresh, observed = _observe(root, target.name, _entries(root), catalog)
        if fresh["state"] != item["state"] or observed != previous:
            raise ValueError(f"Skill changed after planning: {target}")
        if previous is not None:
            _move(target, backup)
            _write(writes, "preserve_previous", backup)
            try:
                _check_copy(backup, target.name, previous)
            except (OSError, ValueError):
                _restore(backup, target)
                _write(writes, "restore", target)
                raise
        if args.action == "uninstall":
            with _directory(backup.parent):
                trash.trash(backup)
            if _exists(backup):
                raise ValueError(f"Trash did not remove the staged Skill: {backup}")
            _write(writes, "trash", backup)
        else:
            if _entries(root).get(_alias(target.name)):
                raise ValueError(f"installation destination became occupied: {target}")
            _move(directory / "new", target)
            _write(writes, args.action, target)
        _finish(directory)
    except WRITE_ERRORS:
        try:
            _recover(directory, root, writes)
        except WRITE_ERRORS as recovery_error:
            if _exists(backup):
                item["backup_path"] = str(backup)
            raise resources.SkillError("recovery_required", f"{recovery_error}; inspect {directory}") from recovery_error
        raise
    if args.action == "update":
        item["backup_path"] = str(backup)
    item["outcome"] = {"install": "installed", "update": "updated", "uninstall": "uninstalled"}[args.action]


def _selection_data(data, args, plan):
    data["items"] = [item for item, _ in plan]
    payload = {"operation": args.action, "root": data["root"], "package_version": data["package_version"],
               "bundle": data["bundle"], "items": data["items"]}
    data["plan_digest"] = resources.digest(payload)
    data["planned_writes"] = [{"operation": args.action, "path": item["path"]}
                              for item, _ in plan if item["outcome"] == "planned"]
    data["applicable"] = not data["pending_transactions"] and all(
        item["outcome"] != "blocked" for item, _ in plan
    )


def _maintenance(args, catalog, data):
    root, data["root_source"] = _root(args)
    state = _control(root)
    data.update(root=str(root), pending_transactions=[str(path) for path in _pending(state)])
    if args.action == "installed":
        data["items"] = [item for item, _ in _observations(root, catalog)]
        return 0

    data.update(dry_run=args.dry_run, writes=[], recovered_transactions=[])
    plan = _plan(args, catalog, root)
    _selection_data(data, args, plan)
    if args.dry_run:
        return 0
    if data["planned_writes"] or data["pending_transactions"]:
        try:
            with _locked_root(root, state, data["writes"]):
                for path in _pending(state):
                    try:
                        _recover(path, root, data["writes"])
                    except WRITE_ERRORS as error:
                        raise resources.SkillError("recovery_required", f"{error}; inspect {path}") from error
                    data["recovered_transactions"].append(str(path))
                data["pending_transactions"] = []
                plan = _plan(args, catalog, root)
                _selection_data(data, args, plan)
                for index, (item, previous) in enumerate(plan):
                    if item["outcome"] != "planned":
                        continue
                    try:
                        _apply(item, previous, args, catalog, root, state, data["writes"])
                    except WRITE_ERRORS as error:
                        item["outcome"] = "failed"
                        category = getattr(error, "category", "write_failed")
                        _note(item, category, str(error))
                        if category == "recovery_required":
                            for remaining, _ in plan[index + 1:]:
                                if remaining["outcome"] == "planned":
                                    remaining["outcome"] = "not_run"
                            break
                data["pending_transactions"] = [str(path) for path in _pending(state)]
        except KeyboardInterrupt:
            data.update(category="cancelled", detail="interrupted; any pending transaction can be recovered on the next write")
            return 130
        except WRITE_ERRORS as error:
            category = getattr(error, "category", "write_failed")
            data.update(category=category, detail=str(error))
            return 75 if category == "lock_busy" else 1
    if any(item["outcome"] in {"blocked", "failed"} for item, _ in plan):
        category = "recovery_required" if data["pending_transactions"] else "skill_operation_failed"
        data.update(category=category, detail="one or more Skill operations could not complete")
        return 1
    return 0


def _print_maintenance(data):
    print(data["root"])
    for item in data["items"]:
        suffix = item["state"] if item["outcome"] == "observed" else f"{item['outcome']} ({item['state']})"
        print(f"{item['name']}: {suffix}")
        for note in item["diagnostics"]:
            print(f"  {note['category']}: {note['message']}")
        if "backup_path" in item:
            print(f"  backup: {item['backup_path']}")
    for path in data["pending_transactions"]:
        print(f"recovery_required: {path}")
    for path in data.get("recovered_transactions", []):
        print(f"recovered: {path}")
    if "detail" in data:
        print(data["detail"], file=sys.stderr)


def run(args):
    catalog = resources.load_catalog()
    data = {"package_version": catalog.package_version, "source": catalog.source}
    if args.action == "list":
        data["skills"] = list(catalog.entries.values())
        return 0, data, lambda: print("\n".join(f"{entry['name']}\t{entry['description']}" for entry in data["skills"]))
    if args.action == "get":
        result, printer = _get(args, catalog, data)
        return 0, result, printer
    if args.action == "path":
        result, printer = path_result(catalog, args.name)
        return 0, result, printer
    data["bundle"] = {name: entry["bundle_sha256"] for name, entry in catalog.entries.items()}
    code = _maintenance(args, catalog, data)
    return code, data, lambda: _print_maintenance(data)
