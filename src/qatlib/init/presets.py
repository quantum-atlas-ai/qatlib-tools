"""Versioned offline resources for the two init presets."""
from importlib.resources import files
import json
from string import Template

from qatlib.project.lake import manifest


PRESETS = ("qatlib", "minimal")
URL = "https://github.com/quantum-atlas-ai/qatlib"
PIN = "5f72bfa81db6e7b64c60b39397577722c660e150"
PROBE_MODULE = "Qatlib.Concepts.Circuit.Reversible.QuantumCircuit.ReversibleCopy.Bennett"


def template(name):
    return files(__package__).joinpath("templates", name).read_text(encoding="utf-8")


def toolchain():
    return template("lean-toolchain").strip()


def requirement():
    return f'[[require]]\nname = "Qatlib"\ngit = "{URL}"\nrev = "{PIN}"\n'


def settings(preset, *, target=None, package=None):
    return Template(template("qatlib.toml")).substitute(
        extends='["builtin:qatlib"]' if preset == "qatlib" else "[]",
        metadata=f'\n[project]\npackage = {json.dumps(package)}\n' if package else "",
        root_cache=(f'\n# This new package has no published cache yet.\n[packages.{target}]\nenabled = false\n'
                    if target and preset == "qatlib" else ""),
        cache_mode="restore" if preset == "qatlib" else "local",
        targets=f'build_targets = ["{target}"]\n' if target else "",
    )


def scaffold(project, name, preset):
    seed = manifest(project, contents=template(f"{preset}-manifest.json").encode("utf-8"))
    direct = [(p["name"], p.get("url"), p.get("inputRev"), p.get("rev"))
              for p in seed["packages"] if not p["inherited"]]
    expected = [("Qatlib", URL, PIN, PIN)] if preset == "qatlib" else []
    if direct != expected or seed["name"] != ("QatlibSeed" if expected else "MinimalSeed"):
        raise ValueError("init lock seed differs from the selected preset")
    seed["name"] = name
    config = Template(template("lakefile.toml")).substitute(name=name)
    if preset == "qatlib":
        config += "\n" + requirement()
    return {path: content.encode("utf-8") for path, content in {
        "lean-toolchain": template("lean-toolchain"),
        "lake-manifest.json": json.dumps(seed, indent=2) + "\n",
        "qatlib.toml": settings(preset, target=name),
        "lake-cache.toml": (template("lake-cache.toml") if preset == "qatlib"
                            else "# No remote cache service is configured.\n"),
        f"{name}.lean": probe(preset == "qatlib"),
        "lakefile.toml": config,
    }.items()}


def probe(qatlib):
    if not qatlib:
        return "import Init\n\nexample : True := True.intro\n"
    return Template(template("Example.lean")).substitute(module=PROBE_MODULE)
