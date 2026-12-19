"""Qatlib Tools command-line entry point and distribution metadata."""


def distribution_version() -> str:
    """Read installed metadata, allowing source checkouts with older metadata."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("qatlib")
    except PackageNotFoundError:
        return version("qatlib-tools")
