"""Flush a safe position before each test, including its setup and teardown."""

import re
import time

import pytest


def location(item):
    # Pytest node IDs and display names can contain arbitrary parameter values.
    # Emit only a conventional source basename and a numeric line number.
    path = item.path.name
    if not re.fullmatch(r"(?:test|case)_[A-Za-z0-9_]{1,120}\.py", path):
        path = "test"
    line = item.location[1]
    return f"{path}:{line + 1}" if type(line) is int and line >= 0 else path


class TestProgress:
    def __init__(self):
        self.ordinal = 0

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        reporter = item.config.pluginmanager.getplugin("terminalreporter")
        if reporter is None:
            return (yield)
        self.ordinal += 1
        position = f"[case {self.ordinal}/{item.session.testscollected}] {location(item)}"
        reporter.write_line(position)
        reporter.flush()
        start = time.monotonic()
        try:
            return (yield)
        finally:
            elapsed = time.monotonic() - start
            if elapsed >= 10:
                reporter.write_line(f"{position} elapsed={elapsed:.1f}s")
                reporter.flush()
