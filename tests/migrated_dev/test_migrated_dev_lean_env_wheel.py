"""Build the actual wheel offline and inspect its versioned manual resources."""
import tests._bootstrap as _bootstrap  # noqa: F401
from email import message_from_bytes
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import tarfile
import tomllib
import unittest
import zipfile

from packaging.requirements import Requirement


class WheelResourcesTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("hatchling"), "wheel gate requires the build backend hatchling")
    def test_wheel_contains_the_complete_installed_manual(self):
        package = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory(prefix="qatlas-wheel-test-") as directory:
            subprocess.run([sys.executable, "-m", "hatchling", "build", "-t", "wheel", "-t", "sdist", "-d", directory],
                           cwd=package, check=True, capture_output=True, text=True, timeout=120)
            wheels = list(Path(directory).glob("*.whl"))
            self.assertEqual(len(wheels), 1)
            with zipfile.ZipFile(wheels[0]) as wheel:
                names = set(wheel.namelist())
                metadata_file, = (name for name in names if name.endswith(".dist-info/METADATA"))
                metadata = message_from_bytes(wheel.read(metadata_file))
                for license_file in ("LICENSE", "NOTICE"):
                    self.assertIn(f"{metadata_file.rsplit('/', 1)[0]}/licenses/{license_file}", names)
                for path in ("resources.py", "supervisor.py", "compiler.py", "runner_config.py", "prepare.py",
                             "checkpoint.py", "r2_cache.py", "setup_runner.sh"):
                    self.assertIn("qatlib/env/" + path, names)
                for filename in ("README.md", "README.en.md"):
                    self.assertEqual((package / filename).read_bytes(), wheel.read("qatlib/manual/" + filename))
                for module in ("qatlib", "qatlib_env", "qatlib_forge", "qatlib_search"):
                    self.assertIn(module + "/__init__.py", names)
                    self.assertNotIn(module + "/pyproject.toml", names)
                for resource in ("qatlib_search/ExportSearchIndex.lean", "qatlib_search/retrieval-report.schema.json"):
                    self.assertNotIn(resource, names)
                self.assertIn("qatlib/retrieve/index.py", names)
                entrypoints, = (name for name in names if name.endswith(".dist-info/entry_points.txt"))
                entrypoint_text = wheel.read(entrypoints)
                self.assertEqual(entrypoint_text.splitlines(), [b"[console_scripts]", b"qatlib = qatlib.cli:main"])
                self.assertEqual(wheel.read("qatlib/skills/qatlib/SKILL.md"),
                                 (package / "skills/qatlib/SKILL.md").read_bytes())
            source, = Path(directory).glob("qatlib-*.tar.gz")
            with tarfile.open(source) as sdist:
                members = {"/".join(Path(name).parts[1:]) for name in sdist.getnames()}
                for resource in (
                    "pyproject.toml", "uv.lock", "README.md", "README.en.md", "PYPI.md", "LICENSE", "NOTICE",
                    "GLOSSARY.md", "GLOSSARY.en.md",
                    "docs/install.md", "docs/en/install.md", "docs/adr/README.md", "docs/en/adr/README.md",
                    "src/qatlib/retrieve/index.py", "skills/qatlib/SKILL.md",
                ):
                    self.assertIn(resource, members)
                self.assertFalse(any(name.startswith((".git/", ".venv/", "site/", ".agent-tasks/",
                                                      ".github/workflows/")) or name.endswith("receipt.json")
                                     for name in members))
                pkg_info, = (member for member in sdist.getmembers() if member.name.endswith("/PKG-INFO"))
                source_metadata = message_from_bytes(sdist.extractfile(pkg_info).read())
                self.assertEqual(source_metadata.as_bytes(), metadata.as_bytes())
            project = tomllib.loads((package / "pyproject.toml").read_text(encoding="utf-8"))["project"]
            self.assertEqual(metadata["Metadata-Version"], "2.4")
            self.assertEqual(metadata["Name"], "qatlib")
            self.assertEqual(metadata["Version"], project["version"])
            self.assertEqual(metadata["Requires-Python"], ">=3.11")
            self.assertEqual(metadata["License-Expression"], "Apache-2.0")
            self.assertEqual(set(metadata.get_all("License-File")), {"LICENSE", "NOTICE"})
            self.assertEqual(metadata["Provides-Extra"], "validation")
            self.assertEqual(set(map(Requirement, metadata.get_all("Requires-Dist"))), {
                *map(Requirement, project["dependencies"]), Requirement('jsonschema>=4; extra == "validation"'),
            })
