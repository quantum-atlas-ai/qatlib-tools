from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile


class WheelPackageDataTests(unittest.TestCase):
    def test_built_wheel_contains_runtime_docs_and_manifests(self):
        root = Path(__file__).parents[1]
        temporary = None
        try:
            wheels = sorted((root / "dist").glob("qatlib-*.whl"))
            if not wheels:
                temporary = tempfile.TemporaryDirectory(prefix="qatlib-wheel-package-data-")
                subprocess.run(["uv", "build", "--wheel", "--offline", "--no-build-isolation",
                                "--python", sys.executable, "--out-dir", temporary.name],
                               cwd=root, check=True, capture_output=True, text=True)
                wheels = sorted(Path(temporary.name).glob("qatlib-*.whl"))
            self.assertTrue(wheels, "uv build did not produce a wheel")
            with zipfile.ZipFile(wheels[-1]) as archive:
                names = set(archive.namelist())
                setup_runner = archive.read("qatlib/env/setup_runner.sh")
                self.assertEqual(archive.read("qatlib/manual/README.md"), (root / "README.md").read_bytes())
                # Local links from the installed manual must resolve offline.
                for resource in (
                    "LICENSE", "CONTRIBUTING.md", "CONTRIBUTING.en.md",
                    ".github/assets/qatlib-tools-wordmark.svg",
                    ".github/assets/qatlib-tools-wordmark-dark.svg",
                ):
                    self.assertEqual(archive.read(f"qatlib/manual/{resource}"), (root / resource).read_bytes())
                topics = list((root / "docs").rglob("*.md"))
                self.assertTrue(topics)
                for topic in topics:
                    self.assertEqual(archive.read(f"qatlib/manual/{topic.relative_to(root).as_posix()}"),
                                     topic.read_bytes())
                self.assertNotIn("qatlib_env/README.md", names)
                self.assertIn(b"github.com", setup_runner)
                self.assertIn(b"ssh.github.com", setup_runner)
                self.assertIn(b"GITHUB_ED25519_KEY", setup_runner)
                self.assertIn("qatlib/lean/source.py", names)
                self.assertFalse(any(name.endswith((".pyc", "/__pycache__/")) for name in names))
        finally:
            if temporary is not None:
                temporary.cleanup()

