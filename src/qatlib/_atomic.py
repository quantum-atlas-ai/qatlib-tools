"""Exclusive publication of a staged directory on the same filesystem."""

import ctypes
import errno
import os
import sys


def install_directory(staged, target):
    """Rename a complete directory without replacing any existing entry."""
    if os.name == "nt":
        staged.rename(target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "linux" and hasattr(libc, "renameat2"):
        status = libc.renameat2(-100, os.fsencode(staged), -100, os.fsencode(target), 1)
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        status = libc.renamex_np(os.fsencode(staged), os.fsencode(target), 4)
    else:
        raise OSError(errno.ENOTSUP, "atomic directory installation is unavailable", str(target))
    if status:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))
