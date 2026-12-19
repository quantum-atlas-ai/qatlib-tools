"""Windows filesystem handles for coordinating shared cache access."""
from contextlib import ExitStack, contextmanager
from pathlib import Path


@contextmanager
def locked_file(path: Path, *, blocking=True):
    """Wait for an exclusive byte-range lock shared by Windows processes."""
    import msvcrt
    import pywintypes
    import win32con
    import win32file

    with path.open("a+b") as file:
        handle = msvcrt.get_osfhandle(file.fileno())
        position = pywintypes.OVERLAPPED()
        flags = win32con.LOCKFILE_EXCLUSIVE_LOCK
        if not blocking:
            flags |= win32con.LOCKFILE_FAIL_IMMEDIATELY
        try:
            win32file.LockFileEx(handle, flags, 1, 0, position)
        except pywintypes.error as error:
            if error.winerror == 33:  # ERROR_LOCK_VIOLATION
                raise BlockingIOError(str(error)) from error
            raise
        try:
            yield
        finally:
            win32file.UnlockFileEx(handle, 1, 0, position)


@contextmanager
def locked_directory(path: Path, *, create: bool = False):
    """Open every ancestor without following reparse points, top down.

    FILE_LIST_DIRECTORY makes FILE_SHARE_DELETE exclusion effective. Sharing
    writes permits the kernel to add the new filename in the pinned directory.
    OPEN_REPARSE_POINT makes the attribute check inspect the link itself.
    """
    import win32file

    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError(f"cache directory contains a parent traversal: {path}")
    with ExitStack() as handles:
        for directory in (*reversed(path.parents), path):
            if create and directory == path:
                directory.mkdir(exist_ok=True)
            handle = win32file.CreateFile(
                str(directory), 0x81, 0x3, None, 3,
                0x02000000 | 0x00200000, None,
                # FILE_READ_ATTRIBUTES | FILE_LIST_DIRECTORY, share read/write, OPEN_EXISTING,
                # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
            )
            handles.callback(handle.Close)
            attributes = win32file.GetFileInformationByHandle(handle)[0]
            if attributes & 0x400 or not attributes & 0x10:
                raise ValueError(f"cache directory is not regular or is symlinked/reparse-point: {directory}")
        yield handle


def read_bounded_file(path: Path, limit: int) -> bytes:
    """Read a regular disk file while excluding replacement and writes."""
    import pywintypes
    import win32file

    try:
        with locked_directory(path.parent):
            # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING, OPEN_REPARSE_POINT.
            handle = win32file.CreateFile(str(path), 0x80000000, 0x1, None, 3, 0x00200000, None)
            try:
                attrs, _, _, _, _, high, low, links, *_ = win32file.GetFileInformationByHandle(handle)
                size = (high << 32) | low
                if attrs & (0x400 | 0x10) or links != 1 or size > limit:
                    raise ValueError("invalid regular file")
                if not size:
                    return b""
                _, data = win32file.ReadFile(handle, size)
                if len(data) != size:
                    raise ValueError("incomplete file read")
                return data
            finally:
                handle.Close()
    except pywintypes.error as error:
        if error.winerror in (2, 3):
            raise FileNotFoundError("file not found") from None
        raise OSError("file unavailable") from None


def replace_mapping(source: Path, directory, name: str, expected: bytes) -> None:
    """Rename a verified source into the pinned destination directory."""
    import win32file

    # GENERIC_READ | DELETE; permit readers, exclude writers and replacement.
    handle = win32file.CreateFile(str(source), 0x80010000, 0x1, None, 3, 0x00200000, None)
    try:
        attributes = win32file.GetFileInformationByHandle(handle)[0]
        if attributes & (0x400 | 0x10):
            raise ValueError(f"cache mapping is not a regular file: {source}")
        _status, content = win32file.ReadFile(handle, len(expected) + 1)
        if content != expected:
            raise ValueError(f"cache mapping changed after validation: {source}")
        # FileRenameInfo rejects the relative form on some Win32 runtimes.
        # Resolve the name from the held directory handle. Its ancestor
        # handles prevent reparse or rename while this path is used.
        if win32file.GetFileInformationByHandle(directory)[0] & 0x400:
            raise ValueError("cache mapping directory became a reparse point")
        destination = Path(win32file.GetFinalPathNameByHandle(directory, 0)) / name
        win32file.SetFileInformationByHandle(handle, win32file.FileRenameInfo, {
            "ReplaceIfExists": True, "RootDirectory": None, "FileName": str(destination),
        })
    finally:
        handle.Close()
