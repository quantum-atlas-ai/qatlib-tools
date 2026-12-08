"""Project-declared verification contract shared by every check entry point.

The tools keep no project-specific schema.  A project declares what ``lake
test`` means (or that it does not exist) and any mandatory audit commands in
``qatlib-env.toml`` / ``[tool.qatlib-env]``; legacy projects that only have a
Lake ``testDriver`` keep their historical behavior without any configuration.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib


@dataclass(frozen=True)
class AuditSpec:
    """One project-declared audit command.

    ``arguments`` may contain one ``{modules}`` placeholder, which expands to
    the zero-or-more module names selected by the current check.
    """

    arguments: tuple[str, ...]


@dataclass(frozen=True)
class VerificationConfig:
    """Explicit verification contract for one project."""

    #: Whether ``lake test`` runs when no explicit configuration exists.
    test_driver: bool = False
    #: Explicit ``[validation].test`` override: force on or off.
    test: bool | None = None
    #: Declared mandatory audit commands.
    audits: tuple[AuditSpec, ...] = ()
    #: Where each effective decision came from, for diagnostics.
    sources: dict[str, str] | None = None

    @property
    def runs_test(self) -> bool:
        if self.test is not None:
            return self.test
        return self.test_driver

    @property
    def requires_audit(self) -> bool:
        return bool(self.audits)

    def audit_commands(self, modules=()) -> list[list[str]]:
        """Expand ``{modules}`` placeholders; scoped module lists pass through."""
        modules = tuple(modules)
        commands = []
        for audit in self.audits:
            arguments: list[str] = []
            substituted = False
            for argument in audit.arguments:
                if argument == "{modules}":
                    substituted = True
                    arguments.extend(modules)
                else:
                    arguments.append(argument.replace("{modules}", " ".join(modules)))
            if not substituted and modules:
                # A declared audit that ignores module scope must not silently
                # claim it audited the requested modules; pass them explicitly.
                arguments.extend(modules)
            commands.append(arguments)
        return commands


def _read(path: Path) -> dict:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    tool = raw.get("tool", {})
    if not isinstance(tool, dict):
        return {}
    return tool.get("qatlib-env", {}) if path.name == "pyproject.toml" else tool.get("qatlib-env", raw)


def _test_driver(project: Path) -> bool:
    """Lake declares ``testDriver``; absence means there is nothing to run."""
    path = project / "lakefile.toml"
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(config.get("testDriver"), str) and bool(config["testDriver"].strip())


def load_verification(project: str | Path, config=None) -> VerificationConfig:
    """Resolve the verification contract from explicit config plus Lake.

    ``config`` accepts an ``EnvConfig`` whose ``metadata`` carries the
    validated ``validation_*`` keys, avoiding a second config read.
    """
    project = Path(project).resolve()
    metadata = getattr(config, "metadata", None)
    if metadata is None:
        from .config import load_config
        metadata = load_config(project).metadata
    sources = getattr(config, "sources", None) or {}
    test = metadata.get("validation_test")
    audits = tuple(AuditSpec(tuple(item)) for item in metadata.get("validation_audit", ()))
    driver = _test_driver(project)
    if driver and test is False and not audits:
        raise ValueError("disabling an existing test driver requires an independent audit contract")
    return VerificationConfig(
        test_driver=driver,
        test=bool(test) if test is not None else None,
        audits=audits,
        sources={key: value for key, value in sources.items() if key.startswith("validation_")},
    )


def check_audit_coverage(project: str | Path, modules=()) -> None:
    """Fail when the declared audit cannot cover the requested module scope.

    Every selected module must be passed to at least one audit command.  A
    declared audit with no ``{modules}`` placeholder has its module arguments
    appended, so it can never silently skip a scoped audit.
    """
    verification = load_verification(project)
    if not verification.requires_audit:
        return
    if not verification.audit_commands(modules):
        raise ValueError("declared audit produced no runnable command")
