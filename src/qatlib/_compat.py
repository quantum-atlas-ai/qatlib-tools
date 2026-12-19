"""Compatibility imports for existing Python consumers through qatlib 0.4.x."""
from importlib import import_module
from runpy import run_module
import sys


def redirect(name: str, target: str) -> None:
    if name == "__main__":
        run_module(target, run_name=name, alter_sys=True)
    else:
        # Preserve module identity as well as class and function identity.
        sys.modules[name] = import_module(target)
