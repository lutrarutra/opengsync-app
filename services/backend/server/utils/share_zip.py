"""File list for downloading a share link as one zip, streamed by nginx's mod_zip (docs/file-share.md).

The app answers with `X-Archive-Files: zip` and one line per entry; mod_zip reads each file from the
internal `/nginx-share/` location, as single downloads do, and streams a stored (uncompressed) zip. Python
never reads file contents.

    - <size> <url-encoded /nginx-share/ location> <name in the zip>     a file, CRC-32 unknown
    0 0 @directory <name in the zip>/                                  a folder

A file is listed only if a single download of it would be served (`SharedFileBrowser.get_file`), and its
real path is re-checked here without the Redis or worker caches (each folder is resolved once per zip): nginx
follows symlinks, so this is the last check before nginx reads the file. Every line is validated again before the list is returned.

The paths the zip starts from (the shared paths, or the requested folder) are opened once (core/file_access.py): one
the service may not read would break the download partway, so it refuses the whole zip up front
(`UnreadableFilesError`). Files below them are not opened, so an unreadable file further down still breaks the zip.
"""
import hashlib
import os
import re
import stat as stat_module
from dataclasses import dataclass
from email.utils import formatdate
from pathlib import Path
from urllib.parse import unquote

from loguru import logger

from ..core import config, file_access, responses
from .shared_file_browser import SharedFileBrowser

# bump when the list format changes, so old ETags never match
FORMAT_VERSION = 1
LOCATION_PREFIX = "/nginx-share/"
# control characters (each line is one entry; mod_zip splits on line breaks), Unicode line breaks,
# and the characters Windows extractors treat as path separators or drive letters
_UNSAFE_NAME_CHARS = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029\\:]")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
_LINE = re.compile(r"(?P<crc>-|0) (?P<size>\d+) (?P<location>\S+) (?P<name>.+)")


class UnreadableFilesError(Exception):
    """Paths the zip starts from that the service may not read (share-root relative, sorted)."""
    def __init__(self, rels: list[Path]):
        self.rels = rels
        super().__init__(f"{len(rels)} file(s) not readable: {', '.join(rel.as_posix() for rel in rels[:5])}")


@dataclass(frozen=True)
class ZipManifest:
    body: str
    # strong: the same files with the same sizes and mtimes give the same zip bytes
    etag: str
    # newest file mtime as an HTTP date, None without files
    last_modified: str | None
    n_files: int
    total_size: int


def is_safe_zip_name(name: str) -> bool:
    """Relative, no `.`/`..`/empty components and nothing an extractor could read as a separator (zip-slip)."""
    name = name.removesuffix("/")
    if not name or name.startswith("/") or _UNSAFE_NAME_CHARS.search(name):
        return False
    return all(part not in ("", ".", "..") for part in name.split("/"))


def is_safe_location(location: str) -> bool:
    """Under `/nginx-share/`, no whitespace (the line is split on spaces) and no `..` once nginx decodes it."""
    if not location.startswith(LOCATION_PREFIX) or any(char.isspace() for char in location):
        return False
    decoded = unquote(location)
    if _CONTROL_CHARS.search(decoded):
        return False
    return all(part not in (".", "..") for part in decoded.split("/"))


def _has_traversal(subpath: Path) -> bool:
    return subpath.is_absolute() or any(part in ("..", ".") for part in subpath.parts)


def _shared_rels(browser: SharedFileBrowser) -> list[Path]:
    """The token's shared paths, share-root relative and sorted; the share root itself is never one."""
    rels = []
    for shared_path in sorted(browser.shared_paths):
        try:
            rel = shared_path.relative_to(browser.root_dir)
        except ValueError:
            continue
        if rel.parts:
            rels.append(rel)
    return rels


def _start_points(browser: SharedFileBrowser, subpath: Path | None) -> list[tuple[Path, str]]:
    """(share-root relative path to walk, its name in the zip). The whole share: every shared path, named by its
    basename, with " (2)", " (3)", … for repeated basenames. A folder at or below a shared path: that folder. A
    folder above shared paths, which browse lists to navigate down: only the shared paths below it, each named by
    its path from that folder, so nothing beside them is ever walked."""
    if subpath is not None:
        if _has_traversal(subpath) or not subpath.parts or not browser.is_safe(subpath) or not (browser.root_dir / subpath).is_dir():
            return []
        rels = _shared_rels(browser)
        if any(subpath.is_relative_to(rel) for rel in rels):
            return [(subpath, subpath.name)]
        below = [rel for rel in rels if rel.is_relative_to(subpath)]
        # a shared path inside another one is already in the zip through that one
        below = [rel for rel in below if not any(rel != other and rel.is_relative_to(other) for other in below)]
        return [
            (rel, (Path(subpath.name) / rel.relative_to(subpath)).as_posix())
            for rel in below
            if browser.is_safe(rel)
        ]

    starts: list[tuple[Path, str]] = []
    taken: set[str] = set()
    for rel in _shared_rels(browser):
        if not browser.is_safe(rel):
            continue
        name, n = rel.name, 1
        while name in taken:
            n += 1
            name = f"{rel.name} ({n})"
        taken.add(name)
        starts.append((rel, name))
    return starts


def _fresh_realpath(full_path: Path, real_dirs: dict[str, str]) -> str:
    """realpath of `full_path` without the request caches; each folder is resolved once per zip (`real_dirs`),
    since resolving costs an lstat per path component, a round trip each on a network mount."""
    parent, name = os.path.split(os.fspath(full_path))
    if os.path.islink(full_path):
        return os.path.realpath(full_path)
    if (real_parent := real_dirs.get(parent)) is None:
        real_parent = real_dirs[parent] = os.path.realpath(parent)
    return os.path.join(real_parent, name)


def _file_entry(browser: SharedFileBrowser, rel: Path, real_dirs: dict[str, str]) -> tuple[int, int, str] | None:
    """(size, mtime_ns, location) of a file a single download would serve, None otherwise."""
    # checked live, not through the Redis file cache: a zip checks thousands of files at once
    if (full_path := browser.get_file(rel, use_cache=False)) is None:
        return None
    # resolved again here, without the request caches: a symlink retargeted outside the share root after the
    # walk was cached is refused, because nginx follows symlinks
    if not Path(_fresh_realpath(full_path, real_dirs)).is_relative_to(browser.root_dir):
        logger.warning(f"Share zip: '{rel}' resolves outside the share root, skipped")
        return None
    try:
        st = os.stat(full_path)
    except OSError:
        return None
    if not stat_module.S_ISREG(st.st_mode):
        return None
    location = responses.x_accel_redirect(Path(config.settings.app_config.share_root) / rel)
    if location is None or not is_safe_location(location):
        logger.warning(f"Share zip: '{rel}' has no safe nginx location, skipped")
        return None
    return st.st_size, st.st_mtime_ns, location


def validate_body(body: str) -> None:
    """Re-checks every line of a finished list; raises instead of letting nginx serve a bad entry."""
    for line in body.splitlines():
        if (match := _LINE.fullmatch(line)) is None:
            raise ValueError(f"Malformed zip list line: {line!r}")
        if match["location"] == "@directory":
            if match["crc"] != "0" or match["size"] != "0" or not match["name"].endswith("/"):
                raise ValueError(f"Malformed zip directory line: {line!r}")
        elif match["crc"] != "-" or not is_safe_location(match["location"]):
            raise ValueError(f"Unsafe zip location: {line!r}")
        if not is_safe_zip_name(match["name"]):
            raise ValueError(f"Unsafe name in zip: {line!r}")


def build_manifest(browser: SharedFileBrowser, subpath: Path | None = None) -> ZipManifest | None:
    """The mod_zip file list for the whole share (`subpath` None) or one folder of it; None when there is
    nothing to download or `subpath` is not a folder of the share. Raises UnreadableFilesError if a path the
    zip starts from may not be read."""
    entries: list[tuple[str, str, int]] = []  # (name, line, mtime_ns)
    real_dirs: dict[str, str] = {}
    starts = _start_points(browser, subpath)
    if refused := file_access.denied([browser.root_dir / start for start, _ in starts]):
        raise UnreadableFilesError(sorted(path.relative_to(browser.root_dir) for path in refused))
    for start, prefix in starts:
        for rel, is_dir in browser.walk_contents(start):
            rest = rel.relative_to(start).as_posix()
            name = prefix if rest == "." else f"{prefix}/{rest}"
            if not is_safe_zip_name(name):
                logger.warning(f"Share zip: '{rel}' has a name that is unsafe in a zip, skipped")
                continue
            if is_dir:
                if browser.is_safe(rel):
                    entries.append((f"{name}/", f"0 0 @directory {name}/", 0))
            elif (file := _file_entry(browser, rel, real_dirs)) is not None:
                size, mtime_ns, location = file
                entries.append((name, f"- {size} {location} {name}", mtime_ns))

    # a folder shared twice (a shared path inside another, or a symlinked folder) would repeat names
    seen: set[str] = set()
    entries = [entry for entry in entries if not (entry[0] in seen or seen.add(entry[0]))]

    files = [(name, line, mtime_ns) for name, line, mtime_ns in entries if not name.endswith("/")]
    if not files:
        return None

    entries.sort(key=lambda entry: entry[0])
    body = "".join(f"{line}\n" for _, line, _ in entries)
    validate_body(body)

    digest = hashlib.sha256(f"v{FORMAT_VERSION}\n".encode())
    for _, line, mtime_ns in entries:
        digest.update(f"{line}\0{mtime_ns}\n".encode())
    newest_ns = max(mtime_ns for _, _, mtime_ns in files)
    return ZipManifest(
        body=body,
        etag=f'"{digest.hexdigest()[:32]}"',
        last_modified=formatdate(newest_ns / 1e9, usegmt=True),
        n_files=len(files),
        total_size=sum(int(line.split(" ", 2)[1]) for _, line, _ in files),
    )
