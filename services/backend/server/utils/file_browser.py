import mimetypes
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from sqlalchemy import orm

from opengsync_db import models, SyncSession, queries as Q, categories as C


# What the data browsers serve: documents, images, tables, plain text, HTML reports and the assets reports load.
# Everything else (bam, fastq.gz, h5ad, ...) is listed but only downloadable through share links.
PROJECT_SERVABLE_EXTENSIONS = frozenset({
    ".pdf",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
    ".csv", ".tsv", ".xlsx", ".xls",
    ".txt", ".log", ".md",
    ".html", ".htm",
    ".css", ".js", ".json", ".woff", ".woff2", ".ttf",
})


# Served as plain text: mimetypes doesn't know .log, and browsers download text/markdown instead of showing it.
_PLAIN_TEXT_EXTENSIONS = frozenset({".txt", ".log", ".md"})


def servable_mimetype(path: Path) -> str:
    if path.suffix.lower() in _PLAIN_TEXT_EXTENSIONS:
        return "text/plain"
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def is_servable(path: Path, extensions: frozenset[str] = PROJECT_SERVABLE_EXTENSIONS) -> bool:
    """Checks the requested name and, for a symlink, its target, so `report.html -> sample.bam` is refused."""
    if path.suffix.lower() not in extensions:
        return False
    try:
        return not path.is_symlink() or path.resolve().suffix.lower() in extensions
    except (OSError, RuntimeError):
        return False


_EXTENSION_ICONS = {
    "bi-file-earmark-text": (".fastq", ".fq", ".fasta", ".fa", ".txt", ".log", ".md", ".vcf", ".bed", ".gtf", ".gff"),
    "bi-file-earmark-binary": (".bam", ".cram", ".bai", ".crai", ".cbcl", ".bcl", ".bgzf", ".sam"),
    "bi-file-earmark-bar-graph": (".h5ad", ".h5", ".hdf5", ".loom", ".rds", ".mtx", ".zarr", ".parquet", ".npz"),
    "bi-file-earmark-spreadsheet": (".csv", ".tsv", ".xlsx", ".xls"),
    "bi-file-earmark-code": (".html", ".htm", ".json", ".yaml", ".yml", ".xml", ".py", ".r", ".sh", ".nf", ".ipynb"),
    "bi-file-earmark-pdf": (".pdf",),
    "bi-file-earmark-image": (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".tif", ".tiff"),
    "bi-file-earmark-zip": (".zip", ".tar", ".tgz", ".bz2", ".xz", ".zst", ".7z"),
}
# compression suffixes that don't change what kind of file it is (reads.fastq.gz is a FASTQ)
_COMPRESSION_SUFFIXES = (".gz", ".bz2", ".xz", ".zst")


def file_icon(name: str, is_dir: bool = False) -> str:
    """Bootstrap icon class for a file or folder name."""
    if is_dir:
        return "bi-folder-fill"
    lower = name.lower()
    for suffix in _COMPRESSION_SUFFIXES:
        if lower.endswith(suffix) and lower.count(".") > 1:
            lower = lower[: -len(suffix)]
            break
    extension = Path(lower).suffix
    for icon, extensions in _EXTENSION_ICONS.items():
        if extension in extensions:
            return icon
    if lower.endswith(_COMPRESSION_SUFFIXES):
        return "bi-file-earmark-zip"
    return "bi-file-earmark"


def is_share_root(rel_path: str | Path) -> bool:
    """`<root>` itself (a mount like BSF_PROJECTS) or the share root: never linked as a data path, only what is below."""
    return len(Path(rel_path).parts) < 2


def infer_data_path_type(full_path: Path) -> C.DataPathType:
    """DataPath.type of a path being added to a project, request, experiment or library."""
    if full_path.is_dir():
        return C.DataPathType.DIRECTORY
    ext = full_path.suffix.lower()
    if ext == ".html":
        return C.DataPathType.HTML
    if ext == ".pdf":
        return C.DataPathType.PDF
    if ext in [".tsv", ".csv"]:
        return C.DataPathType.TABLE
    if ext in [".xlsx", ".xls"]:
        return C.DataPathType.EXCEL
    if ext in [".png", ".jpg", ".jpeg", ".gif", ".tiff", ".bmp"]:
        return C.DataPathType.IMAGE
    return C.DataPathType.CUSTOM


# Paths one Share or Associate may take from the insider browser's selection; keeps the GET that opens the form short.
MAX_SELECTED_PATHS = 50


def is_within_root(root_dir: Path, subpath: str | Path) -> bool:
    """True if `root_dir / subpath` resolves inside `root_dir`. Rejects `..` escapes, absolute paths, and symlinks pointing outside."""
    try:
        return (Path(root_dir) / subpath).resolve().is_relative_to(Path(root_dir).resolve())
    except (ValueError, RuntimeError, OSError):
        return False


# SharePath.path is a String(512)
MAX_SHARE_PATH_LENGTH = 512


def _leaves_root(relative: str) -> bool:
    return relative == os.pardir or relative.startswith(os.pardir + os.sep) or os.path.isabs(relative)


def _resolve_dotdot(path: str) -> str:
    """`path` with `..` resolved as the filesystem does (after a symlink, `..` is the target's parent, not the link's)
    but its last name kept, so a link at the end keeps its own path, as `SharedFileBrowser._is_safe_resolving` does."""
    head, tail = os.path.split(path.rstrip(os.sep))
    if tail in ("", os.curdir, os.pardir):
        return os.path.realpath(path)
    return os.path.join(os.path.realpath(head), tail)


def resolve_share_path(share_root: str, path: str) -> str:
    """`path` relative to the share root, as stored in SharePath.path. Symlinks are kept, not followed: a linked file
    or folder is shared under the link's path and serves its target, as in the Data tab. Its real path must still be
    inside the share root. Raises ValueError with the field's error message."""
    p = os.path.join(share_root, path)
    if not os.path.exists(p):
        raise ValueError("No longer exists on the share: it was probably moved or deleted recently. Remove it and try again.")

    if os.pardir in Path(path).parts:
        relative = os.path.relpath(_resolve_dotdot(p), os.path.realpath(share_root))
    else:
        relative = os.path.relpath(os.path.normpath(p), os.path.normpath(share_root))
    real = os.path.relpath(os.path.realpath(p), os.path.realpath(share_root))
    if _leaves_root(relative) or _leaves_root(real):
        raise ValueError("Path is outside of share root.")
    # a link to the share root would share all of it
    if relative == os.curdir or real == os.curdir:
        raise ValueError("The share root itself cannot be shared.")
    if len(relative) > MAX_SHARE_PATH_LENGTH:
        raise ValueError(f"Path is longer than {MAX_SHARE_PATH_LENGTH} characters.")
    return relative


@dataclass
class BrowserPath:
    path: Path
    rel_path: Path
    data_paths: list[models.DataPath]
    is_dir: bool | None = None
    size: int | None = None
    mtime: float | None = None
    exists: bool = True
    # shown instead of the name: a Data tab row that stands for several folders, e.g. "run/libraries/req_1"
    label: str | None = None


class FileBrowser:
    def __init__(self, root_dir: Path, session: SyncSession):
        self.root_dir = Path(root_dir)
        self.session = session

    def list_contents(
        self, subpath: Path = Path(),
        limit: int | None = None, offset: int | None = None,
        sort_by: Literal["name", "size", "mtime"] | None = "name",
        sort_order: Literal["asc", "desc"] = "asc",
    ) -> list[BrowserPath]:
        if not self._is_safe(subpath):
            return []

        full_path = self.root_dir / subpath

        def sort_by_name(p: Path):
            return p.name.lower()

        def sort_by_size(p: Path):
            try:
                return p.stat().st_size
            except (FileNotFoundError, PermissionError):
                return -1

        def sort_by_mtime(p: Path):
            try:
                return p.stat().st_mtime
            except (FileNotFoundError, PermissionError):
                return -1

        match sort_by:
            case "name":
                key_func = sort_by_name
            case "size":
                key_func = sort_by_size
            case "mtime":
                key_func = sort_by_mtime
            case _:
                key_func = sort_by_name

        if full_path.exists() and full_path.is_dir():
            counter = 0
            paths: list[BrowserPath] = []
            dir_paths = sorted(list(full_path.iterdir()), key=key_func, reverse=(sort_order == "desc"))
            remaining_offset = offset or 0
            for path in dir_paths:
                if remaining_offset:
                    remaining_offset -= 1
                    continue

                if not self._is_safe(path.relative_to(self.root_dir)):
                    continue

                data_paths = self.session.get_all(
                    statement=Q.data_path.select(
                        path=path.relative_to(self.root_dir).as_posix(),
                    ),
                    limit=None,
                    options=[
                        orm.joinedload(models.DataPath.project),
                        orm.joinedload(models.DataPath.seq_request),
                        orm.joinedload(models.DataPath.library),
                        orm.joinedload(models.DataPath.experiment),
                    ],
                )

                paths.append(BrowserPath(
                    path=path,
                    rel_path=path.relative_to(self.root_dir),
                    data_paths=list(data_paths),
                ))

                counter += 1
                if limit is not None and counter >= limit:
                    break
            return paths
        return []

    def _is_safe(self, subpath: Path) -> bool:
        return is_within_root(self.root_dir, subpath)
