"""Invocation-scoped CI ports for project adapters and compatibility callers."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from pathlib import Path
from types import MappingProxyType

from qatlib.env.telemetry import Phase, span


@dataclass(frozen=True)
class GateSpec:
    """Optional project callbacks. Ports receive the legacy implementation for delegation.

    Hook signatures are `hook(default, *args, **kwargs)` with the same
    arguments as the corresponding legacy function. A whole-gate port takes
    a RunContext. All configuration is confined to that invocation.
    """
    build: Callable | None = None
    lint: Callable | None = None
    build_gate: Callable | None = None
    profile: Callable | None = None
    source_import_gate: Callable | None = None
    prepare_identity: Callable | None = None
    root_traces: Callable | None = None
    restore_ltars: Callable | None = None
    command: Callable | None = None
    credential_variables: Mapping[str, str | tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self):
        variables = {package: names if isinstance(names, str) else tuple(names)
                     for package, names in self.credential_variables.items()}
        object.__setattr__(self, "credential_variables", MappingProxyType(variables))


@dataclass(frozen=True)
class RunContext:
    project: Path
    env: Mapping[str, str] = field(repr=False)
    spec: GateSpec = field(default_factory=GateSpec)

    def __post_init__(self):
        env = dict(self.env)
        if self.spec.credential_variables:
            aliases = json.loads(env.get("QATLIB_CACHE_KEY_VARIABLES", "{}"))
            if not isinstance(aliases, dict):
                raise ValueError("QATLIB_CACHE_KEY_VARIABLES must be a JSON object")
            aliases.update(self.spec.credential_variables)
            env["QATLIB_CACHE_KEY_VARIABLES"] = json.dumps(aliases)
        object.__setattr__(self, "project", Path(self.project).resolve())
        object.__setattr__(self, "env", MappingProxyType(env))


_active = ContextVar("qatlib_gate_context", default=None)


def adapt(port: str, default, *args, project=None, **kwargs):
    context = _active.get()
    if context is not None and (project is None or Path(project).resolve() == context.project):
        hook = getattr(context.spec, port)
        if hook is not None:
            return hook(default, *args, **kwargs)
    return default(*args, **kwargs)


def run_gate(name: str, context: RunContext):
    """Run a gate with its existing admission/CI environment, returning its result."""
    from qatlib.env import ci

    defaults = {
        "build": (Phase.BUILD, lambda ctx: ci.build(ctx.project, dict(ctx.env))),
        "lint": (Phase.LINT_GATE, lambda ctx: ci._run_lint(ctx.project, dict(ctx.env))),
        "build_gate": (Phase.BUILD_GATE, lambda ctx: ci.build_gate(dict(ctx.env))),
    }
    if name not in defaults:
        raise ValueError("unknown CI gate")
    phase, default = defaults[name]
    callback = getattr(context.spec, name) or default
    token = _active.set(context)
    try:
        with span(phase, env=context.env):
            return callback(context)
    finally:
        _active.reset(token)
