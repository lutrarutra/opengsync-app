"""Before data is released: can the download service read the shared paths?

A file or folder it may not read cannot be downloaded through the link (docs/file-share.md#unreadable-files), so
releasing opens each shared path once (core/file_access.py). Only the shared paths themselves: their contents are
not walked, so a release costs one round trip per path, however much data lies below.
"""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from ..core import file_access
from .parsing import filter_subpaths


@dataclass
class ReadableCheck:
    # share-root relative, sorted
    unreadable: list[str] = field(default_factory=list)
    # shared paths that do not exist
    missing: list[str] = field(default_factory=list)
    checked: int = 0

    @property
    def ok(self) -> bool:
        return not self.unreadable


def check_data_paths(root_dir: Path, data_paths: Iterable[str]) -> ReadableCheck:
    result = ReadableCheck()
    existing: dict[Path, str] = {}
    for data_path in sorted(filter_subpaths(list(data_paths))):
        full_path = root_dir / data_path
        if full_path.exists():
            existing[full_path] = data_path
        else:
            result.missing.append(data_path)

    result.unreadable = sorted(existing[full_path] for full_path in file_access.denied(list(existing)))
    result.checked = len(existing)
    return result
