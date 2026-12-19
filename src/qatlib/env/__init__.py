"""Portable Lean workspace and repository infrastructure (standard library only)."""

def __getattr__(name: str) -> str:
    if name == "__version__":
        from qatlib import distribution_version

        return distribution_version()
    raise AttributeError(name)
