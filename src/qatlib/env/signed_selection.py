"""Verify the complete signed Qatlib mapping before selecting any archive for a consumer."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import platform
import re
import subprocess
import tempfile

from qatlib.env.admission import CacheError
from qatlib.env.artifact_state import parse_manifest
from qatlib.env.project_inputs import _git

_SHA256 = re.compile("[a-f0-9]{64}")
_INPUTS = ("Qatlib", "Qatlib.lean", "lakefile.toml", "lean-toolchain", "lake-manifest.json")
_DRIVERS = ("scripts/audit.lean", "scripts/lint.lean", "scripts/test_kernel_audit_runtime.py",
            "scripts/complete_outputs.py", ".github/workflows/build.yml")
_GATES = {"build_wfail", "lint", "axiom_audit", "negative_fixtures"}


def _require(ok, message):
    if not ok:
        raise CacheError(f"Qatlib verification receipt: {message}")


def _hash(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def _canonical(value) -> str:
    return _hash((json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode())


def _bounded(path: Path, limit: int) -> bytes:
    _require(path.is_file(), "evidence must be a regular file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    _require(0 < len(data) <= limit, "unexpected evidence size")
    return data


def verified_bytes(project: Path, receipt: Path, signature: Path, trusted_key: Path) -> bytes:
    """Verify exactly the bytes read. The trust root must come from outside the checkout."""
    _require(trusted_key.is_absolute() and not trusted_key.resolve().is_relative_to(project.resolve()),
             "provide an independently trusted public key outside the project")
    raw = _bounded(receipt, 64 << 20)
    proof = _bounded(signature, 128)
    key = _bounded(trusted_key, 4096)
    _require(len(proof) == 64, "expected an Ed25519 signature")
    with tempfile.TemporaryDirectory(prefix="qatlib-receipt-") as temp:
        root = Path(temp)
        for name, data in (("receipt", raw), ("signature", proof), ("public.pem", key)):
            (root / name).write_bytes(data)
        try:
            der = subprocess.check_output(["openssl", "pkey", "-pubin", "-in", "public.pem", "-outform", "DER"],
                                          cwd=root, timeout=10, stderr=subprocess.PIPE)
            _require(len(der) == 44 and der.startswith(bytes.fromhex("302a300506032b6570032100")),
                     "expected an Ed25519 public key")
            subprocess.run(["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", "public.pem",
                            "-in", "receipt", "-sigfile", "signature"], cwd=root, timeout=45,
                           capture_output=True, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            raise CacheError("cannot verify Qatlib receipt with the supplied trust root") from error
    return raw


def _inventory(root: Path, rev: str):
    rows = []
    for entry in _git(root, "ls-tree", "-rz", rev, "--", "Qatlib", "Qatlib.lean").split(b"\0"):
        if not entry:
            continue
        meta, path = entry.decode().split("\t", 1)
        if path.endswith(".lean"):
            mode, kind, oid = meta.split()
            _require(mode in ("100644", "100755") and kind == "blob", "invalid source entry")
            rows.append(dict(path=path, module=path[:-5].replace("/", "."), source_oid=oid))
    _require(len(rows) > 1 and len({r["module"] for r in rows}) == len(rows)
             and any(r["module"] == "Qatlib" for r in rows), "incomplete source inventory")
    return sorted(rows, key=lambda r: r["module"])


@dataclass(frozen=True)
class Selection:
    receipt_sha256: str
    mapping_sha256: str
    mappings: dict[str, str]
    archives: dict[str, str]
    compiled: dict[str, dict[str, str]]

    def check_mapping(self, raw: bytes):
        _require(_hash(raw) == self.mapping_sha256, "mapping digest mismatch")
        _, actual, _ = parse_manifest(raw)
        rows = [json.loads(line) for line in raw.splitlines()[1:]]
        _require(actual == self.mappings and len(rows) == len(actual)
                 and all(len(row) == 2 and row[0] in actual for row in rows),
                 "mapping coverage, descriptor or duplicate entry mismatch")

    def verify_outputs(self, root: Path):
        """Do not treat presence, a trace, or a successful exit alone as proof of an exact local hit."""
        library = root / ".lake/build/lib/lean"
        for module, outputs in self.compiled.items():
            path = library.joinpath(*module.split("."))
            for extension, expected in outputs.items():
                file = path.with_suffix(extension)
                _require(file.is_file() and file.resolve() == file and _hash(file.read_bytes()) == expected,
                         f"compiled output differs from the signed closure: {module}{extension}")

    def evidence(self):
        return {"receipt_sha256": self.receipt_sha256, "mapping_sha256": self.mapping_sha256,
                "mapping_rows": len(self.mappings), "selected_archives": len(self.archives),
                "scope": "project-imports", "complete_revision": False}


def _validate(payload, root, revision, local_platform, names, digest):
    _require(payload["schema"] == "qatlib.verification-receipt.v1", "unsupported schema")
    producer = payload["producer"]
    upstream = "quantum-atlas-ai/qatlib-staging"
    _require(producer["repo"] == upstream and producer["ref"] == "refs/heads/main"
             and producer["workflow_ref"] == upstream + "/.github/workflows/build.yml@refs/heads/main"
             and re.fullmatch("[a-f0-9]{40}", producer["commit"])
             and all(re.fullmatch("[1-9][0-9]{0,19}", producer[k]) for k in ("run", "run_attempt")),
             "unexpected producer")
    _require(payload["platform"] == local_platform, "compiler/platform mismatch")
    source = payload["source"]
    inventory = _inventory(root, revision)
    ids = _git(root, "rev-parse", *(f"{revision}:{p}" for p in _INPUTS)).replace(b"\r\n", b"\n")
    _require(source["tree"] == _git(root, "rev-parse", revision + "^{tree}").decode().strip()
             and source["input_tree"] == _hash(ids) and source["modules"] == inventory
             and source["module_inventory_sha256"] == _canonical(inventory), "source tree or inventory mismatch")
    _require(source["toolchain"] == (root / "lean-toolchain").read_text().strip()
             and source["lock_sha256"] == _hash((root / "lake-manifest.json").read_bytes())
             and source["driver_sha256"] == {p: _hash(_git(root, "show", revision + ":" + p)) for p in _DRIVERS}
             and source["axiom_allowlist"] == ["Classical.choice", "Quot.sound", "propext"],
             "toolchain, lock or verification policy differs")
    audit = payload["audit"]
    logs = payload["gate_logs"]
    _require(payload["gate_status"] == {gate: "success" for gate in _GATES}
             and set(logs) == _GATES and all(_SHA256.fullmatch(v) for v in logs.values())
             and audit["log_sha256"] == logs["axiom_audit"] and audit["modules"] == len(inventory)
             and all(type(audit[k]) is int and audit[k] >= 0 for k in ("modules", "declarations", "public", "private"))
             and audit["declarations"] > 0 and audit["declarations"] == audit["public"] + audit["private"],
             "incomplete build or audit evidence")
    rows = payload["module_evidence"]
    _require(_SHA256.fullmatch(payload["outputs_sha256"]) and len(rows) == len(inventory)
             and _canonical(rows) == payload["module_evidence_sha256"], "incomplete module evidence")
    mappings, archives, compiled, archive_shas = {}, {}, {}, {}
    for wanted, row in zip(inventory, rows):
        module, key, archive = row["module"], row["dep_hash"], row["archive"]
        _require(all(row[k] == v for k, v in wanted.items()) and re.fullmatch("[0-9a-f]{16}", key)
                 and key not in mappings and re.fullmatch(r"[0-9a-f]{16}\.ltar", archive)
                 and _SHA256.fullmatch(row["archive_sha256"]) and _SHA256.fullmatch(row["source_sha256"]),
                 "invalid or duplicate module identity")
        _require(archive_shas.setdefault(archive, row["archive_sha256"]) == row["archive_sha256"],
                 "conflicting archive digests")
        mappings[key] = archive
        required = {".olean"} if module == "Qatlib" else {".olean", ".olean.private", ".olean.server"}
        outputs = row["compiled"]
        _require(required <= outputs.keys() and all(_SHA256.fullmatch(v) for v in outputs.values()),
                 "incomplete compiled output identities")
        if module in names:
            _require(_hash((root / wanted["path"]).read_bytes()) == row["source_sha256"],
                     f"source digest differs for {module}")
            archives[archive] = row["archive_sha256"]
            compiled[module] = {ext: outputs[ext] for ext in required}
    _require(names and set(compiled) == names, "selection is not covered by signed modules")
    return Selection(digest, payload["outputs_sha256"], mappings, archives, compiled)


def verified_selection(project, root, revision, names, args, installed):
    raw = verified_bytes(project, args.receipt, args.signature, args.trusted_key)
    try:
        version = subprocess.check_output([str(installed.lean), "--version"], text=True,
                                          timeout=20, stderr=subprocess.PIPE).strip()
        local_platform = dict(system=platform.system(), machine=platform.machine(),
                              libc=list(platform.libc_ver()), lean_version=version)
        _require(installed.lock == (root / "lean-toolchain").read_text().strip(),
                 "consumer and dependency toolchains differ")
        return _validate(json.loads(raw), root, revision, local_platform, names, _hash(raw))
    except CacheError:
        raise
    except (OSError, KeyError, IndexError, AttributeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        raise CacheError("invalid or unreadable signed Qatlib source evidence") from exc
