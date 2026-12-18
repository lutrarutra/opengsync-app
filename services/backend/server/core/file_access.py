"""Whether the service may read a file, as nginx will find out when it serves it (docs/file-share.md#unreadable-files).

In prod the share mount is sshfs: every open runs on the storage server as the service account, while the owners
shown locally are fake and `access()` is not forwarded. Mode bits and `os.access` therefore cannot tell; only an
open can. A file it may not open would reach nginx and come back as nginx's bare 403.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# each open is a round trip to the storage server, so many files are checked in parallel
WORKERS = 16


def permission_denied(path: str | Path) -> bool:
    """True only if opening `path` for reading is refused; a missing file is another error, left to the caller.
    Works on folders too: on sshfs, opening one asks the server to list it."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except PermissionError:
        return True
    except OSError:
        return False
    os.close(fd)
    return False


def denied(paths: list[Path], workers: int = WORKERS) -> list[Path]:
    """The paths of `paths` that `permission_denied` refuses, in their order."""
    if len(paths) <= 1:
        return [path for path in paths if permission_denied(path)]
    with ThreadPoolExecutor(max_workers=min(workers, len(paths)), thread_name_prefix="file-access") as pool:
        results = list(pool.map(permission_denied, paths))
    return [path for path, refused in zip(paths, results) if refused]
