"""Create a real test link or report the exact missing Windows privilege."""
from unittest import SkipTest


def make_symlink(path, target, *, directory=False):
    try:
        path.symlink_to(target, target_is_directory=directory)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            raise SkipTest("Windows account cannot create symbolic links") from error
        raise
