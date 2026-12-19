"""Versioned Skill resources and the manifest shared with managed copies."""

from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files
import json
from pathlib import Path
import re
import stat
import tomllib


NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
REFERENCE = re.compile(r"references/[a-z0-9]+(?:-[a-z0-9]+)*\.md")
SHA256 = re.compile(r"[0-9a-f]{64}")
RELEASE_VERSION = re.compile(r"(?:(\d+)!)?(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?(?:\.post(\d+))?", re.ASCII)
PHASES = ("a", "b", "rc", "final")
RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(10))}
MANIFEST = ".qatlib-skill.json"


class SkillError(ValueError):
    def __init__(self, category, detail):
        self.category = category
        super().__init__(detail)


def valid_name(value):
    return (isinstance(value, str) and len(value) <= 64
            and NAME.fullmatch(value) is not None and value not in RESERVED_NAMES)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(value):
    return sha256(canonical_json(value)).hexdigest()


def decode_json(raw):
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)


def file_record(relative, content):
    return {"path": relative, "size": len(content), "sha256": sha256(content).hexdigest()}


def version_order(version):
    from packaging.version import Version

    parsed = Version(version)
    if parsed.is_devrelease or parsed.local is not None:
        return None
    phase, number = parsed.pre or ("final", 0)
    return _order(parsed.epoch, parsed.release, phase, number, parsed.post)


def _order(epoch, release, phase, number, post):
    release = list(release)
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    return [epoch, release, PHASES.index(phase), number, post if post is not None else -1]


def _valid_order(order):
    if order is None:
        return True
    if not isinstance(order, list) or len(order) != 5:
        return False
    epoch, release, phase, number, post = order
    return (all(type(i) is int for i in (epoch, phase, number, post))
            and epoch >= 0 and 0 <= phase <= 3 and number >= 0 and post >= -1
            and (phase != 3 or number == 0)
            and isinstance(release, list) and bool(release)
            and all(type(i) is int and i >= 0 for i in release)
            and (len(release) == 1 or release[-1] != 0))


def _validate_version(record):
    version = record.get("package_version")
    order = record["version_order"]
    if not isinstance(version, str) or not version or not _valid_order(order):
        raise ValueError("invalid package version")
    if order is not None:
        match = RELEASE_VERSION.fullmatch(version)
        if not match:
            raise ValueError("package version does not match its order")
        epoch, release, phase, number, post = match.groups()
        expected = _order(int(epoch or 0), map(int, release.split(".")), phase or "final",
                          int(number or 0), int(post) if post is not None else None)
        if order != expected:
            raise ValueError("package version does not match its order")


def _validate_inventory(record):
    inventory = record.get("files")
    if not isinstance(inventory, list):
        raise ValueError("invalid file inventory")
    paths = []
    for entry in inventory:
        if not isinstance(entry, dict) or entry.keys() != {"path", "size", "sha256"}:
            raise ValueError("invalid file record")
        path, size, checksum = entry["path"], entry["size"], entry["sha256"]
        if (not isinstance(path, str) or (path != "SKILL.md" and not REFERENCE.fullmatch(path))
                or type(size) is not int or size < 0
                or not isinstance(checksum, str) or not SHA256.fullmatch(checksum)):
            raise ValueError("invalid file record")
        paths.append(path)
    if "SKILL.md" not in paths or paths != sorted(set(paths)) or record.get("bundle_sha256") != digest(inventory):
        raise ValueError("inconsistent Skill inventory or bundle digest")


def validate_manifest(record, name):
    if (not isinstance(record, dict)
            or record.keys() != {"schema", "producer", "name", "package_version", "version_order", "bundle_sha256", "files"}
            or type(record["schema"]) is not int or record["schema"] != 1 or record["producer"] != "qatlib"
            or not valid_name(name) or record["name"] != name):
        raise ValueError("invalid managed Skill manifest")
    _validate_version(record)
    _validate_inventory(record)
    return record


def redirected(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def regular(path, *, directory=False):
    info = path.lstat()
    is_type = stat.S_ISDIR if directory else stat.S_ISREG
    if redirected(info) or not is_type(info.st_mode):
        raise ValueError(f"expected a regular {'directory' if directory else 'file'}: {path}")
    return info


def inventory_paths(directory, *, managed=False):
    """Inspect the exact supported layout without entering unexpected directories."""
    regular(directory, directory=True)
    paths = set()
    for entry in directory.iterdir():
        if managed and entry.name == MANIFEST:
            continue
        if entry.name == "references":
            regular(entry, directory=True)
            references = list(entry.iterdir())
            if not references:
                raise ValueError(f"empty references directory: {entry}")
            for reference in references:
                relative = f"references/{reference.name}"
                if not REFERENCE.fullmatch(relative):
                    raise ValueError(f"unexpected Skill file: {reference}")
                regular(reference)
                paths.add(relative)
        elif entry.name == "SKILL.md":
            regular(entry)
            paths.add(entry.name)
        else:
            raise ValueError(f"unexpected Skill entry: {entry}")
    if "SKILL.md" not in paths:
        raise ValueError(f"missing Skill entry point: {directory / 'SKILL.md'}")
    return sorted(paths)


def build_catalog(root, package_version, order):
    import yaml

    entries = []
    for directory in sorted(root.iterdir()):
        if directory.name.startswith(".") or directory.name in {"catalog.json", "hatch_build.py", "__pycache__"}:
            continue
        name = directory.name
        if not valid_name(name):
            raise ValueError(f"invalid bundled Skill name: {name}")
        inventory = []
        for relative in inventory_paths(directory):
            content = directory.joinpath(relative).read_bytes()
            document = content.decode("utf-8")
            if relative == "SKILL.md":
                lines = document.splitlines()
                if not lines or lines[0] != "---" or "---" not in lines[1:]:
                    raise ValueError(f"missing Skill frontmatter: {directory}")
                metadata = yaml.safe_load("\n".join(lines[1:lines.index("---", 1)]))
                description = metadata.get("description") if isinstance(metadata, dict) else None
                if not isinstance(description, str) or not 0 < len(description.strip()) <= 1024 or metadata.get("name") != name:
                    raise ValueError(f"invalid Skill frontmatter: {directory}")
            inventory.append(file_record(relative, content))
        entries.append({"name": name, "description": description.strip(), "files": inventory,
                        "bundle_sha256": digest(inventory)})
    if not entries:
        raise ValueError("no bundled Skills")
    return {"schema": 1, "package_version": package_version, "version_order": order, "skills": entries}


@dataclass(frozen=True)
class Catalog:
    root: object
    source: str
    package_version: str
    version_order: list | None
    entries: dict

    def require(self, name):
        if not valid_name(name) or name not in self.entries:
            raise SkillError("usage", f"unknown Skill: {name}")
        return self.entries[name]

    def resource(self, name, relative):
        return self.root.joinpath(name, *relative.split("/"))

    def read(self, name, relative):
        entry = next(item for item in self.require(name)["files"] if item["path"] == relative)
        raw = self.resource(name, relative).read_bytes()
        if file_record(relative, raw) != entry:
            raise SkillError("invalid_catalog", f"bundled Skill resource differs from the catalog: {name}/{relative}")
        return raw

    def path(self, name):
        self.require(name)
        path = self.resource(name, "SKILL.md")
        if not isinstance(path, Path):
            raise SkillError("resource_not_on_disk", f"{name} is not on disk; read it with qatlib skills get")
        self.read(name, "SKILL.md")
        return path.absolute()

    def manifest(self, name):
        entry = self.require(name)
        return {"schema": 1, "producer": "qatlib", "name": name, "package_version": self.package_version,
                "version_order": self.version_order, "bundle_sha256": entry["bundle_sha256"], "files": entry["files"]}


def _checkout_catalog():
    package = Path(__file__).resolve().parent
    checkout = package.parents[1]
    metadata = checkout / "pyproject.toml"
    if package.parent.name != "src" or not metadata.is_file():
        raise ValueError("the packaged Skill catalog is missing")
    project = tomllib.loads(metadata.read_text(encoding="utf-8")).get("project", {})
    if project.get("name") != "qatlib" or not isinstance(project.get("version"), str):
        raise ValueError("the packaged Skill catalog is missing")
    root, version = checkout / "skills", project["version"]
    try:
        from packaging.version import Version

        version = str(Version(version))
        order = version_order(version)
    except ModuleNotFoundError as error:
        if error.name != "packaging":
            raise
        order = None
    return root, build_catalog(root, version, order)


def load_catalog():
    from qatlib import distribution_version

    root = files("qatlib").joinpath("skills")
    try:
        if root.is_dir():
            record = decode_json(root.joinpath("catalog.json").read_bytes())
            source = "package"
            if record["package_version"] != distribution_version():
                raise ValueError("Skill catalog version differs from the installed distribution")
        else:
            root, record = _checkout_catalog()
            source = "checkout"
        if type(record["schema"]) is not int or record["schema"] != 1:
            raise ValueError("unsupported Skill catalog")
        _validate_version(record)
        entries = {}
        for entry in record["skills"]:
            name = entry["name"]
            if not valid_name(name) or name in entries or not isinstance(entry["description"], str):
                raise ValueError("invalid or duplicate bundled Skill")
            _validate_inventory(entry)
            for item in entry["files"]:
                if not root.joinpath(name, *item["path"].split("/")).is_file():
                    raise ValueError(f"missing bundled Skill resource: {name}/{item['path']}")
            entries[name] = entry
        if not entries:
            raise ValueError("no bundled Skills")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise SkillError("invalid_catalog", str(error)) from error
    return Catalog(root, source, record["package_version"], record["version_order"], dict(sorted(entries.items())))
