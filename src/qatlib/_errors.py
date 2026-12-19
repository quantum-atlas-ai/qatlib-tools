"""Failures shared by project models and command services."""


class CacheError(ValueError):
    """Required dependency or cache state could not be prepared or reused."""


class IndexUnavailable(ValueError):
    """The retrieval index is missing or no longer describes its sources."""


class QueryInputError(ValueError):
    """The requested retrieval query exceeds its input limits."""


class SnapshotUnavailable(ValueError):
    """A literature snapshot is absent, invalid, or differs from the trusted pin."""
