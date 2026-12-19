"""Internal Windows launcher: never start the command before Job attachment."""
import subprocess
import sys


def _wait(name):
    import ctypes
    from ctypes import wintypes

    # The event name is unique and the parent owns it before Popen. Opening it
    # fails closed if the parent is already gone; no fallback executes commands.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenEventW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    event = kernel.OpenEventW(0x00100000, False, name)  # SYNCHRONIZE
    if not event:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(event, 0xFFFFFFFF) != 0:  # INFINITE, WAIT_OBJECT_0
            raise OSError("Windows launch gate wait failed")
    finally:
        kernel.CloseHandle(event)


def main():
    _wait(sys.argv[1])
    return subprocess.call(sys.argv[2:])


if __name__ == "__main__":
    from _winapi import ExitProcess

    ExitProcess(main())
