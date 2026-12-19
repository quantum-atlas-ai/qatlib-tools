"""Paths to the handbook and Skills in source and installed distributions."""
from pathlib import Path


_PACKAGE = Path(__file__).resolve().parent
_CHECKOUT = _PACKAGE.parents[1]


def manual(lang="zh"):
    root = _PACKAGE / "manual"
    if not root.is_dir():
        root = _CHECKOUT
    directory = root / "docs"
    if lang == "en":
        directory /= "en"
    return root / ("README.en.md" if lang == "en" else "README.md"), {
        path.stem: path for path in sorted(directory.glob("*.md"))
    }


def skills():
    root = _PACKAGE / "skills"
    if not root.is_dir():
        root = _CHECKOUT / "skills"
    return {path.parent.name: path for path in sorted(root.glob("*/SKILL.md")) if path.is_file()}
