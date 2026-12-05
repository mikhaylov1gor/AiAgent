"""Keep a local bind source stable until Docker finishes mounting it."""
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import stat


@contextmanager
def pinned_directory(path: Path):
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("Expected an existing canonical absolute directory")
    with ExitStack() as stack:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            create.restype = wintypes.HANDLE
            close = kernel.CloseHandle
            close.argtypes = [wintypes.HANDLE]
            # Pin every component top-down. OPEN_REPARSE_POINT avoids following
            # a substitution; sharing only READ denies delete/rename/reparse edits.
            for part in (*reversed(path.parents), path):
                handle = create(str(part), 0x80, 1, None, 3, 0x02200000, None)
                if handle == wintypes.HANDLE(-1).value:
                    raise ctypes.WinError(ctypes.get_last_error())
                stack.callback(close, handle)
                if part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("The approved path includes a reparse point")
            yield path
        elif os.path.isdir("/proc/self/fd"):
            flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
            fd = os.open(path.anchor, flags)
            stack.callback(os.close, fd)
            for part in path.parts[1:]:
                fd = os.open(part, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            # Local native Linux Engine resolves the host process's pinned FD.
            yield Path(f"/proc/{os.getpid()}/fd/{fd}")
        else:
            raise ValueError("Approved binds require Windows or a native Linux Docker host")
