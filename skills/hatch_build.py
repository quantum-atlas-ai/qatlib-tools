"""Generate and verify the catalog each time a distribution is built."""

from pathlib import Path
import runpy
from tempfile import TemporaryDirectory

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class SkillCatalogHook(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        source = root / "skills"
        helpers = runpy.run_path(str(root / "src/qatlib/_skill_catalog.py"))
        package_version = self.metadata.version
        catalog = helpers["build_catalog"](source, package_version, helpers["version_order"](package_version))
        raw = helpers["canonical_json"](catalog) + b"\n"
        if version == "editable":
            return  # The editable installation reads the actual checkout.
        shipped = source / "catalog.json"
        if shipped.exists() and raw != shipped.read_bytes():
            raise ValueError("Skill catalog in the source distribution differs from the bundled files")
        self.temporary = TemporaryDirectory(prefix="qatlib-skill-catalog-")
        generated = Path(self.temporary.name) / "catalog.json"
        generated.write_bytes(raw)
        destination = "skills"
        if self.target_name == "wheel":
            destination = "qatlib/skills"
            for entry in catalog["skills"]:
                name = entry["name"]
                build_data["force_include"][str(source / name)] = f"{destination}/{name}"
        build_data["force_include"][str(generated)] = f"{destination}/catalog.json"

    def finalize(self, version, build_data, artifact_path):
        if hasattr(self, "temporary"):
            self.temporary.cleanup()
