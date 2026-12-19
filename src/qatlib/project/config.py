"""One read-only, validated configuration pipeline for policy and execution."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import os
from pathlib import Path
import re
import tomllib
from typing import Mapping

from qatlib.project.envvars import env_value
from qatlib.project.git import source_roots, source_scope

RESOURCE_KEYS = frozenset({"jobs", "lean_threads", "memory_budget", "heavy_jobs", "heavy_job_slots", "lake_lookahead",
                           "heavy_patterns", "module_timeout", "stage_timeout"})
BUDGET_DEFAULTS = {"max_cold_modules": 15, "max_reverse_modules": 15,
                   "require_explicit_local_heavy": True}
ROUTE_DEFAULTS = {"source_roots": ["."], "cache_dir": ".lake", "local_pool_mib": 24576,
                  "local_pool_cpu": 4, "cloud_platform": "auto"}
PROFILE_KEYS = frozenset({"repository", "workflow", "library", "tests", "ref", "cache_repository",
                          "cache_bucket", "cache_key_variable", "gitea_host", "search_source_roots",
                          "search_module_roots"})
VALIDATION_KEYS = frozenset({"test", "audit"})
CI_KEYS = frozenset({"lint", "legacy_metadata_adapter"})
PASSTHROUGH_KEYS = frozenset({"validation_test", "validation_audit", "ci_lint",
                              "ci_legacy_metadata_adapter"})
ENV_FIELDS = {
    "source_roots": ("QATLIB_SOURCE_ROOTS",), "cache_dir": ("QATLIB_CACHE_DIR",),
    "search_source_roots": ("QATLIB_SEARCH_SOURCE_ROOTS",),
    "search_module_roots": ("QATLIB_SEARCH_MODULE_ROOTS",),
    "local_pool_mib": ("QATLIB_POOL_BUDGET_MIB",), "local_pool_cpu": ("QATLIB_POOL_CPU",),
    "repository": ("QATLIB_REPOSITORY",), "workflow": ("QATLIB_WORKFLOW",),
    "cloud_platform": ("QATLIB_CLOUD_PLATFORM",), "library": ("QATLIB_LIBRARY",),
    "tests": ("QATLIB_TEST_TARGET",),
    "jobs": ("QATLIB_JOBS",), "lean_threads": ("QATLIB_LEAN_THREADS", "LEAN_NUM_THREADS"),
    "memory_budget": ("QATLIB_MEMORY_BUDGET",), "heavy_jobs": ("QATLIB_HEAVY_JOBS",),
    "heavy_job_slots": ("QATLIB_HEAVY_JOB_SLOTS",), "lake_lookahead": ("QATLIB_LAKE_LOOKAHEAD",),
    "heavy_patterns": ("QATLIB_HEAVY_PATTERNS",), "module_timeout": ("QATLIB_MODULE_TIMEOUT",),
    "stage_timeout": ("QATLIB_STAGE_TIMEOUT",),
    "max_cold_modules": ("QATLIB_MAX_COLD_MODULES",),
    "max_reverse_modules": ("QATLIB_MAX_REVERSE_MODULES",),
}


def memory_bytes(value: object) -> int:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("memory size must be an integer byte count or a size string")
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGTPE]?)(?:i?B)?\s*", str(value), re.I)
    if not match:
        raise ValueError(f"invalid memory size: {value!r}")
    result = int(float(match[1]) * 1024 ** (" KMGTPE".index(match[2].upper())))
    if result < 1:
        raise ValueError("memory size must be positive")
    return result


def local_file(project: Path, name: str, env=None) -> Path | None:
    """Select this worktree's file, then the primary checkout's (never copy it)."""
    project = project.resolve()
    path = project / name
    if path.exists():
        if not path.is_file():
            raise ValueError(f"{path}: local configuration must be a regular file")
        return path
    primary = source_roots(project, os.environ if env is None else env).primary
    if primary is not None:
        path = primary / name
        if path.is_file():
            return path
    return None


def _validate(values: Mapping[str, object], source: str, *, strings: bool = False) -> dict:
    result = {}
    aliases = {"default_jobs": "jobs", "default_memory_mib": "memory_budget"}
    allowed = set(ROUTE_DEFAULTS) | PROFILE_KEYS | RESOURCE_KEYS | BUDGET_DEFAULTS.keys() | aliases.keys()
    # Canonical spelling wins over aliases in the same table, regardless of order.
    for key in sorted(values, key=lambda k: k not in aliases):
        value = values[key]
        if key not in allowed:
            raise ValueError(f"{source}: unknown configuration options: {key}")
        if key in {"jobs", "default_jobs", "lean_threads", "heavy_jobs", "heavy_job_slots", "lake_lookahead", "local_pool_mib",
                   "local_pool_cpu", "default_memory_mib", "max_cold_modules", "max_reverse_modules"}:
            if strings and isinstance(value, str) and value.isdigit():
                value = int(value)
            minimum = 0 if key in BUDGET_DEFAULTS or key == "lake_lookahead" else 1
            if type(value) is not int or value < minimum:
                raise ValueError(f"{source}: {key} must be an integer >= {minimum}")
            if key == "default_memory_mib":
                value = max(2048, value) * 1024**2
        elif key in {"source_roots", "heavy_patterns", "search_source_roots", "search_module_roots"}:
            if strings and isinstance(value, str):
                value = [part.strip() for part in value.split(",") if part.strip()]
            if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) and v for v in value):
                raise ValueError(f"{source}: {key} must be an array of nonempty strings")
            if key == "source_roots" and not value:
                raise ValueError(f"{source}: source_roots must not be empty")
            value = list(value)
        elif key in {"module_timeout", "stage_timeout"}:
            if strings:
                try:
                    value = float(value)
                except (ValueError, TypeError):
                    raise ValueError(f"{source}: {key} must be a nonnegative finite number") from None
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{source}: {key} must be a nonnegative finite number")
        elif key == "require_explicit_local_heavy":
            if type(value) is not bool:
                raise ValueError(f"{source}: {key} must be a boolean")
            if not value:
                raise ValueError(f"{source}: persistent local-heavy permission is forbidden; use --allow-local-heavy")
        elif key == "memory_budget":
            value = memory_bytes(value)
        elif not isinstance(value, str) or not value.strip():
            raise ValueError(f"{source}: {key} must be a nonempty string")
        if key == "cloud_platform" and value not in {"auto", "github", "gitea"}:
            raise ValueError(f"{source}: cloud_platform must be auto, github, or gitea")
        result[aliases.get(key, key)] = value
    return result


def read_layer(path: Path, *, explicit: bool = False) -> dict:
    if not path.exists() and not explicit:
        return {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: invalid TOML: {error}") from error
    tool = raw.get("tool", {})
    if not isinstance(tool, dict):
        raise ValueError(f"{path}: tool must be a TOML table")
    data = tool.get("qatlib-env", {}) if path.name == "pyproject.toml" else tool.get("qatlib-env", raw)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: qatlib-env must be a TOML table")
    return _settings(data, str(path))


def _settings(data, source):
    result = _validate({k: v for k, v in data.items() if k not in {"resources", "budget", "validation", "ci"}}, source)
    for section, allowed in (("resources", RESOURCE_KEYS | {"default_jobs", "default_memory_mib"}),
                             ("budget", BUDGET_DEFAULTS.keys()),
                             ("validation", VALIDATION_KEYS), ("ci", CI_KEYS)):
        nested = data.get(section, {})
        if not isinstance(nested, dict):
            raise ValueError(f"{source}: {section} must be a TOML table")
        unknown = set(nested) - set(allowed)
        if unknown:
            kind = "resource" if section == "resources" else section
            raise ValueError(f"{source}: unknown {kind} options: {', '.join(sorted(unknown))}")
        if section == "validation":
            result.update(_validate_validation(nested, f"{source}.{section}"))
        elif section == "ci":
            result.update(_validate_ci(nested, f"{source}.{section}"))
        else:
            result.update(_validate(nested, f"{source}.{section}"))
    return result


def _validate_validation(values: Mapping[str, object], source: str) -> dict:
    result = {}
    if "test" in values:
        if type(values["test"]) is not bool:
            raise ValueError(f"{source}: test must be a boolean")
        result["validation_test"] = values["test"]
    if "audit" in values:
        audit = values["audit"]
        if (not isinstance(audit, (list, tuple)) or not audit
                or not all(isinstance(item, str) and item.strip() for item in audit)):
            raise ValueError(f"{source}: audit must be a nonempty array of command arguments")
        if sum(item == "{modules}" for item in audit) > 1:
            raise ValueError(f"{source}: audit may contain the {{modules}} placeholder at most once")
        result["validation_audit"] = (tuple(audit),)
    return result


def _validate_ci(values: Mapping[str, object], source: str) -> dict:
    result = {}
    if "lint" in values:
        hooks = values["lint"]
        if (not isinstance(hooks, (list, tuple))
                or not all(isinstance(hook, (list, tuple)) and hook
                           and all(isinstance(argument, str) and argument.strip() for argument in hook)
                           for hook in hooks)):
            raise ValueError(f"{source}: lint must be an array of nonempty command arrays")
        result["ci_lint"] = tuple(tuple(hook) for hook in hooks)
    if "legacy_metadata_adapter" in values:
        adapter = values["legacy_metadata_adapter"]
        if not isinstance(adapter, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", adapter):
            raise ValueError(f"{source}: legacy_metadata_adapter must be a Python package name")
        result["ci_legacy_metadata_adapter"] = adapter
    if "lint" in values and "legacy_metadata_adapter" in values:
        raise ValueError(f"{source}: configure either ci.lint hooks or legacy_metadata_adapter, not both")
    return result


def layers(project: Path, env: Mapping[str, str], inherited=None) -> list[tuple[str, dict]]:
    result = []
    from qatlib.project.lake import inferred_profile
    result.append((f"lake:{project / 'lakefile.toml'}", inferred_profile(project)))
    if inherited is None:
        from qatlib.project.inheritance import resolve
        inherited = resolve(project, env)
    root, exports, provenance = inherited
    runner_config = env_value(env, "QATLIB_RUNNER_CONFIG", None)
    from qatlib.locations import config_paths
    host = [(f"user:{path}", read_layer(path)) for path in config_paths(env)]
    runner = []
    if runner_config:
        path = Path(runner_config)
        runner.append((f"runner:{path}", read_layer(path, explicit=True)))
    if not root:
        result.extend(runner + host)
    shared = [project / "pyproject.toml"]
    if not root:
        shared.append(project / "qatlib-env.toml")
    if not any(path.exists() for path in shared):
        shared = [project / "python/pyproject.toml"]
    for path in shared:
        result.append((f"workspace:{path}", read_layer(path)))
    if root:
        # Named profiles own resource settings. Keep verification declarations
        # from a project that also serves older clients via qatlib-env.toml.
        legacy = project / "qatlib-env.toml"
        if legacy.is_file():
            declared = read_layer(legacy)
            result.append((f"workspace:{legacy}", {k: v for k, v in declared.items() if k in PASSTHROUGH_KEYS}))
        from qatlib.project.inheritance import group, has_profile, project_metadata
        metadata = project_metadata(project)
        settings = {k: v for k, v in root.items() if k not in
                    {"schema", "extends", "packages", "profiles", "promotion", "project", "defaults", "prepare"}}
        if metadata.get("source_roots"):
            settings.setdefault("source_roots", metadata["source_roots"])
        result.append(("workspace:qatlib.toml", _settings(settings, "qatlib.toml")))
        if profile := env.get("QATLIB_PROFILE"):
            selected = group(exports, "profiles", profile)
            if not has_profile(exports, profile):
                raise ValueError(f"unknown qatlib profile {profile!r}")
            for key, value in selected.items():
                if key not in {"build_targets", "lake_options", "cache_mode"}:
                    result.append((provenance[f"profiles.{profile}.{key}"], {key: value}))
    elif env.get("QATLIB_PROFILE"):
        raise ValueError("named profiles require qatlib.toml")
    if root:
        result.extend(host + runner)
    local = local_file(project, ".qatlib-env.local.toml", env)
    if local:
        result.append((f"local:{local}", read_layer(local)))
    return result


@dataclass(frozen=True)
class BudgetConfig:
    max_cold_modules: int = 15
    max_reverse_modules: int = 15
    require_explicit_local_heavy: bool = True


@dataclass(frozen=True)
class EnvConfig:
    source_roots: tuple[str, ...] = (".",)
    cache_dir: str = ".lake"
    local_pool_mib: int = 24576
    local_pool_cpu: int = 4
    default_jobs: int = 2
    default_memory_mib: int = 2048
    cloud_platform: str = "auto"
    repository: str | None = None
    workflow: str | None = None
    metadata: dict[str, object] = field(default_factory=dict)
    resource_values: dict[str, object] = field(default_factory=dict)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    sources: dict[str, str] = field(default_factory=dict)
    inheritance: dict[str, str] = field(default_factory=dict)
    exports: dict = field(default_factory=dict)
    profile: dict = field(default_factory=dict)
    promotion: dict = field(default_factory=dict)
    profile_name: str | None = None
    hook_offline: bool = False

    @classmethod
    def from_mapping(cls, data: Mapping[str, object]) -> "EnvConfig":
        passthrough = {key: data[key] for key in PASSTHROUGH_KEYS if key in data}
        values = _validate({key: value for key, value in data.items() if key not in passthrough},
                           "configuration")
        values.update(passthrough)
        defaults = {**ROUTE_DEFAULTS, **BUDGET_DEFAULTS, **values}
        return cls(source_roots=tuple(defaults["source_roots"]), cache_dir=defaults["cache_dir"],
                   local_pool_mib=defaults["local_pool_mib"], local_pool_cpu=defaults["local_pool_cpu"],
                   default_jobs=int(values.get("jobs", 2)),
                   default_memory_mib=max(2048, int(values.get("memory_budget", 2048 * 1024**2)) // 1024**2),
                   cloud_platform=defaults["cloud_platform"], repository=values.get("repository"),
                   workflow=values.get("workflow"), metadata=values,
                   resource_values={k: v for k, v in values.items() if k in RESOURCE_KEYS},
                   budget=BudgetConfig(**{k: defaults[k] for k in BUDGET_DEFAULTS}))

    def explain(self) -> dict:
        routing = {k: getattr(self, k) for k in ROUTE_DEFAULTS.keys() | {"repository", "workflow"}}
        if isinstance(routing.get("repository"), str):
            routing["repository"] = re.sub(r"(https?://)[^\s/@]+@", r"\1[redacted]@", routing["repository"])
        return {"routing": routing,
                "budget": asdict(self.budget), "sources": self.sources, "inheritance": self.inheritance}


RENAMED_SETTINGS = RESOURCE_KEYS | {"local_pool_mib", "local_pool_cpu", "max_cold_modules", "max_reverse_modules"}


def load_config(project: str | Path = ".", env: Mapping[str, str] | None = None,
                cli: Mapping[str, object] | None = None) -> EnvConfig:
    environment = os.environ if env is None else env
    project = Path(project).resolve()
    with source_scope(project, environment):
        return _load_config(project, environment, cli)


def _load_config(project, environment, cli):
    from qatlib.project.inheritance import controls, group, promotion_routes, resolve

    inherited = resolve(project, environment)
    root, exports, provenance = inherited
    defaults, hook = controls(root)
    profile = environment.get("QATLIB_PROFILE") or defaults.get("profile")
    if profile:
        environment = {**environment, "QATLIB_PROFILE": profile}
    merged, sources = {}, dict.fromkeys(ROUTE_DEFAULTS.keys() | BUDGET_DEFAULTS.keys(), "automatic")
    for source, values in layers(project, environment, inherited):
        if not source.startswith("workspace:") and set(values) & PASSTHROUGH_KEYS:
            raise ValueError("verification and CI hooks must be declared in project configuration")
        merged.update(values)
        sources.update(dict.fromkeys(values, source))
    for key, variables in ENV_FIELDS.items():
        for variable in variables:
            if key in RENAMED_SETTINGS and variable.startswith("QATLIB_"):
                value = env_value(environment, variable, None)
            else:
                value = environment.get(variable)
            if value is not None:
                merged.update(_validate({key: value}, f"environment:{variable}", strings=True))
                sources[key] = f"environment:{variable}"
                break
    for key, value in (cli or {}).items():
        if value is not None:
            parsed = _validate({key: value}, "command-line", strings=True)
            merged.update(parsed)
            sources.update(dict.fromkeys(parsed, "command-line"))
    config = EnvConfig.from_mapping(merged)
    object.__setattr__(config, "sources", sources)
    object.__setattr__(config, "inheritance", provenance)
    object.__setattr__(config, "exports", exports)
    object.__setattr__(config, "profile", group(exports, "profiles", profile))
    object.__setattr__(config, "profile_name", profile)
    object.__setattr__(config, "hook_offline", hook.get("offline", False))
    object.__setattr__(config, "promotion", promotion_routes(root))
    return config


def choose_mode(policy: str, *, cold: bool = False, memory_mib: int = 0,
                full_gate: bool = False, pool_mib: int = 24576) -> str:
    if policy not in {"auto", "local", "cloud"}:
        raise ValueError("policy must be auto, local, or cloud")
    # A local preference cannot cancel an unsafe/heavy recommendation.
    return "cloud" if policy == "cloud" or cold or full_gate or memory_mib > pool_mib else "local"
