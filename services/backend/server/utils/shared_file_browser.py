import os
import html
import hashlib
import stat as stat_module
from pathlib import Path
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from collections.abc import Iterable, Iterator
from typing import Any, Literal

from opengsync_db import models
from opengsync_db.fs_index.ignore import OS_JUNK_REGEX

from ..core import exceptions as exc
from ..core.redis import RedisClient
from .file_browser import BrowserPath
from .parsing import filter_subpaths
from .share_ignore import ShareIgnore, cached_realpath, cached_dir_flag
from . import share_fs_cache, fs_index


@dataclass
class DAVProp:
    name: str
    value: str


@dataclass
class DAVPropStat:
    props: list[DAVProp]
    status_code: int
    status_text: str


@dataclass
class DAVResponse:
    href: str
    propstats: list[DAVPropStat]


class SharedFileBrowser:
    OS_JUNK_REGEX = OS_JUNK_REGEX

    @classmethod
    def _is_junk(cls, path: Path) -> bool:
        return bool(cls.OS_JUNK_REGEX.search(path.name) or cls.OS_JUNK_REGEX.search(path.as_posix()))

    def __init__(
        self,
        root_dir: Path,
        shared_paths: Iterable[str],
        cache_key: str,
        redis: RedisClient | None = None,
    ):
        """`cache_key` must change whenever `shared_paths` does: cached listings and safety checks are stored under it.

        Paths are seen from the links' side: a shared path that is a symlink, or lies below one, is listed and served
        under its own path, not its target's, and downloads get the target's content (nginx follows the link).
        Real paths are only checked to stay inside `root_dir` (`_is_safe`).
        """
        # realpaths cached per worker in prod (share_ignore.PROCESS_CACHE_TTL): each one is an lstat per component on sshfs
        self.root_dir = Path(cached_realpath(os.fspath(root_dir)))
        self.cache_key = cache_key
        self.redis = redis
        # not resolved: a symlinked data path keeps the link's path
        self.shared_paths = [Path(os.path.normpath(self.root_dir / shared_path)) for shared_path in shared_paths]
        self.ignore = ShareIgnore(self.root_dir)
        self._cycle_dirs: dict[str, bool] = {}

    @classmethod
    def for_share_token(
        cls,
        root_dir: Path,
        share_token: models.ShareToken,
        redis: RedisClient | None = None,
    ) -> "SharedFileBrowser":
        # a token's paths only change through the admin shares page, which clears its cache
        # (share_fs_cache.invalidate), so its uuid is a stable cache key
        return cls(
            root_dir,
            shared_paths=[share_path.path for share_path in share_token.paths],
            cache_key=share_token.uuid,
            redis=redis,
        )

    @classmethod
    def for_data_paths(
        cls,
        root_dir: Path,
        owner: str,
        data_paths: Iterable[str],
        redis: RedisClient | None = None,
    ) -> "SharedFileBrowser":
        """The data paths of one project, request, experiment or library; `owner` names it, e.g. "project:12"."""
        shared_paths = sorted(filter_subpaths(list(data_paths)))
        # adding or removing a data path yields a new key, so the cache never needs invalidating
        digest = hashlib.sha256("\n".join(shared_paths).encode("utf-8")).hexdigest()[:16]
        return cls(
            root_dir,
            shared_paths=shared_paths,
            cache_key=f"{owner}:{digest}",
            redis=redis,
        )

    @staticmethod
    def _sorted_with_stats(
        paths_with_stats: list[tuple[Path, os.stat_result]],
        sort_by: Literal["name", "size", "mtime"],
        sort_order: Literal["asc", "desc"],
    ) -> list[tuple[Path, os.stat_result]]:
        def sort_key(item: tuple[Path, os.stat_result]):
            path, path_stat = item
            if sort_by == "size":
                return path_stat.st_size
            if sort_by == "mtime":
                return path_stat.st_mtime
            return path.name.casefold()

        return sorted(paths_with_stats, key=sort_key, reverse=sort_order == "desc")

    def _to_browser_paths(self, paths_with_stats: list[tuple[Path, os.stat_result]]) -> list[BrowserPath]:
        return [
            BrowserPath(
                path=path,
                rel_path=path.relative_to(self.root_dir),
                data_paths=[],
                is_dir=stat_module.S_ISDIR(path_stat.st_mode),
                size=path_stat.st_size,
                mtime=path_stat.st_mtime,
            )
            for path, path_stat in paths_with_stats
        ]

    def is_above_shared(self, subpath: Path) -> bool:
        """Whether `subpath` is a folder above some shared path and inside none: `list_roots` lists it."""
        full_path = self.root_dir / subpath
        if any(full_path.is_relative_to(shared_path) for shared_path in self.shared_paths):
            return False
        return any(shared_path.is_relative_to(full_path) for shared_path in self.shared_paths)

    def list_roots(
        self,
        subpath: Path = Path(),
        sort_by: Literal["name", "size", "mtime"] = "name",
        sort_order: Literal["asc", "desc"] = "asc",
    ) -> list[BrowserPath]:
        """The shared paths below `subpath` (the top level, or a folder `is_above_shared`), grouped by their folders.

        Where shared paths branch, their common folder is one row, listed with `list_roots` again when opened. A chain
        of folders down to a single shared path collapses into a row for that path, labelled with the whole chain
        ("run/libraries/req_1"), so only the shared paths themselves are data path rows.
        Paths missing from storage are listed last with `exists=False`, so an unmounted share doesn't look like no data.
        """
        cached = share_fs_cache.get_roots(
            self.redis, self.cache_key, subpath=subpath.as_posix(), sort_by=sort_by, sort_order=sort_order,
        )
        if cached is not None:
            try:
                return self._paths_from_cache(cached)
            except (KeyError, TypeError, ValueError):
                pass

        base = self.root_dir / subpath
        # shared paths are free of nesting (for_data_paths, filter_subpaths), so one ends every chain it is on
        below: dict[str, list[tuple[str, ...]]] = {}
        for shared_path in self.shared_paths:
            if shared_path == base or not shared_path.is_relative_to(base):
                continue
            if self._is_junk(shared_path) or not self._is_safe(shared_path):
                continue
            parts = shared_path.relative_to(base).parts
            below.setdefault(parts[0], []).append(parts)

        rows: list[tuple[Path, str, os.stat_result]] = []
        missing: list[BrowserPath] = []

        def add_missing(parts: tuple[str, ...]) -> None:
            path = base.joinpath(*parts)
            missing.append(BrowserPath(
                path=path,
                rel_path=path.relative_to(self.root_dir),
                data_paths=[],
                is_dir=False,
                size=0,
                mtime=0,
                exists=False,
                label="/".join(parts),
            ))

        for first, members in below.items():
            node: tuple[str, ...] = (first,)
            while node not in members and len(next_parts := {parts[len(node)] for parts in members}) == 1:
                node = (*node, next_parts.pop())
            path = base.joinpath(*node)
            try:
                rows.append((path, "/".join(node), path.stat()))
            except OSError:
                # a missing common folder: list the shared paths it held, not one row hiding them
                for parts in members:
                    add_missing(parts)

        def sort_key(row: tuple[Path, str, os.stat_result]):
            _, label, path_stat = row
            if sort_by == "size":
                return path_stat.st_size
            if sort_by == "mtime":
                return path_stat.st_mtime
            return label.casefold()

        result = [
            BrowserPath(
                path=path,
                rel_path=path.relative_to(self.root_dir),
                data_paths=[],
                is_dir=stat_module.S_ISDIR(path_stat.st_mode),
                size=path_stat.st_size,
                mtime=path_stat.st_mtime,
                label=label,
            )
            for path, label, path_stat in sorted(rows, key=sort_key, reverse=sort_order == "desc")
        ]
        # no size or mtime to sort by, so missing paths follow the name direction
        result.extend(sorted(
            missing,
            key=lambda path: (path.label or "").casefold(),
            reverse=sort_by == "name" and sort_order == "desc",
        ))
        share_fs_cache.set_roots(
            self.redis,
            self.cache_key,
            [self._path_to_cache(path) for path in result],
            subpath=subpath.as_posix(),
            sort_by=sort_by,
            sort_order=sort_order,
        )
        return result

    def list_contents(
        self,
        subpath: Path = Path(),
        limit: int | None = None,
        offset: int = 0,
        sort_by: Literal["name", "size", "mtime"] = "name",
        sort_order: Literal["asc", "desc"] = "asc",
    ) -> list[BrowserPath]:
        # the key pins the shared paths and unsafe subpaths are cached as empty, so a hit needs no safety check
        cached = share_fs_cache.get_listing(
            self.redis,
            self.cache_key,
            subpath=subpath.as_posix(),
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        if cached is not None:
            try:
                return [path for path in self._paths_from_cache(cached) if not self._is_junk(path.rel_path)]
            except (KeyError, TypeError, ValueError):
                pass

        full_path = self.root_dir / subpath
        result: list[BrowserPath] = []

        if self.is_safe(subpath) and full_path.is_dir():
            paths_with_stats: list[tuple[Path, os.stat_result]] = []
            for path in full_path.iterdir():
                if self._is_junk(path):
                    continue
                # stat first: knowing file or folder saves the ignore check a stat of its own
                try:
                    path_stat = path.stat()
                except OSError:
                    continue
                if not self._is_safe(path, is_dir=stat_module.S_ISDIR(path_stat.st_mode)):
                    continue
                paths_with_stats.append((path, path_stat))

            paths_with_stats = self._sorted_with_stats(paths_with_stats, sort_by, sort_order)
            if offset:
                paths_with_stats = paths_with_stats[offset:]
            if limit is not None:
                paths_with_stats = paths_with_stats[:limit]
            result = self._to_browser_paths(paths_with_stats)
            if not offset:
                fs_index.touch(self.redis, subpath)

        share_fs_cache.set_listing(
            self.redis,
            self.cache_key,
            [self._path_to_cache(path) for path in result],
            subpath=subpath.as_posix(),
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        return result

    def _path_to_cache(self, path: BrowserPath) -> dict[str, Any]:
        return {
            "rel_path": path.rel_path.as_posix(),
            "is_dir": path.is_dir,
            "size": path.size,
            "mtime": path.mtime,
            "exists": path.exists,
            "label": path.label,
        }

    def _paths_from_cache(self, paths: list[dict[str, Any]]) -> list[BrowserPath]:
        result = []
        for item in paths:
            rel_path = Path(item["rel_path"])
            result.append(BrowserPath(
                path=self.root_dir / rel_path,
                rel_path=rel_path,
                data_paths=[],
                is_dir=item["is_dir"],
                size=item["size"],
                mtime=item["mtime"],
                exists=item.get("exists", True),
                label=item.get("label"),
            ))
        return result

    def get_file(self, subpath: Path = Path(), use_cache: bool = True) -> Path | None:
        """The file at `subpath` if it is shared. Misses are cached too, so a new file can take `FILE_TTL` to appear.

        A hit is not re-checked against the filesystem; callers serving the file re-check that it still exists.
        `use_cache=False` skips Redis, for callers that check thousands of files in one go (zip lists).
        """
        if self._is_junk(subpath):
            return None

        full_path = self.root_dir / subpath
        if use_cache:
            cached = share_fs_cache.get_file(self.redis, self.cache_key, subpath=subpath.as_posix())
            if cached is not None:
                try:
                    return full_path if cached["is_file"] else None
                except (KeyError, TypeError):
                    pass

        is_file = self.is_safe(subpath) and full_path.is_file()
        if use_cache:
            share_fs_cache.set_file(self.redis, self.cache_key, {"is_file": is_file}, subpath=subpath.as_posix())
        return full_path if is_file else None

    @staticmethod
    def _is_cycle_link(path: Path, is_link: bool | None = None) -> bool:
        """A symlink to its own folder or one above it: following it lists the same folder at every depth."""
        if not (is_link if is_link is not None else path.is_symlink()):
            return False
        target = path.resolve()
        return target.is_dir() and path.parent.resolve().is_relative_to(target)

    def _dir_passes_through_cycle(self, directory: Path) -> bool:
        """Whether `directory` or any folder above it, below root_dir, is a cycle link. Every file in a folder
        shares the answer, so it is kept per request, and per worker in prod (as the `.ngsignore` caches are)."""
        key = os.fspath(directory)
        if (known := self._cycle_dirs.get(key)) is not None:
            return known
        if directory == self.root_dir or not directory.is_relative_to(self.root_dir):
            result = False
        else:
            result = self._dir_passes_through_cycle(directory.parent) or cached_dir_flag(
                f"cycle:{self.root_dir}:{key}", lambda: self._is_cycle_link(directory),
            )
        self._cycle_dirs[key] = result
        return result

    def _passes_through_cycle(self, full_path: Path, is_link: bool | None = None) -> bool:
        """Whether any component of the unresolved `full_path` below root_dir is a cycle link."""
        if full_path == self.root_dir:
            return False
        return self._dir_passes_through_cycle(full_path.parent) or self._is_cycle_link(full_path, is_link=is_link)

    def _real_path(self, full_path: Path, is_link: bool) -> Path:
        """Where `full_path` really is: a link's target, otherwise its folder's real path (cached per folder) plus its name."""
        if is_link:
            return Path(os.path.realpath(full_path))
        return Path(self.ignore._real_dir(os.fspath(full_path.parent))) / full_path.name

    def _is_safe(self, full_path: Path, is_dir: bool | None = None, is_link: bool | None = None) -> bool:
        """Whether `full_path`, as the share shows it (symlinks not followed), may be listed and served: it is a
        shared path, lies below one or is a folder above one, and its real path stays inside root_dir. The real path
        is checked for every path, not only links: below a symlinked folder, a plain file's real path is elsewhere.
        Pass `is_dir`/`is_link` when known: each saves a stat, which is a round trip on a network mount."""
        try:
            if not full_path.is_relative_to(self.root_dir):
                return False
            if not any(
                full_path.is_relative_to(shared_path) or shared_path.is_relative_to(full_path)
                for shared_path in self.shared_paths
            ):
                return False
            if is_link is None:
                is_link = full_path.is_symlink()
            if self._is_cycle_link(full_path, is_link=is_link):
                return False
            if not self._real_path(full_path, is_link).is_relative_to(self.root_dir):
                return False
            return not self.ignore.is_ignored(full_path, is_dir=is_dir, is_link=is_link)
        except (ValueError, RuntimeError, OSError):
            return False

    def is_safe(self, subpath: Path) -> bool:
        """Public method to check if a subpath is safe"""
        try:
            full_path = self.root_dir / subpath
            if subpath.is_absolute() or ".." in subpath.parts or full_path == self.root_dir:
                return self._is_safe_resolving(full_path)
            # one lstat for the path itself; the folders above it come from the per-folder caches
            is_link = full_path.is_symlink()
            if self.ignore.is_ignored(full_path, is_link=is_link):
                return False
            # checked before resolving: shared/self/self/sub resolves to shared/sub
            if self._passes_through_cycle(full_path, is_link=is_link):
                return False
            return self._is_safe(full_path, is_link=is_link)
        except (ValueError, RuntimeError, OSError):
            return False

    def _is_safe_resolving(self, full_path: Path) -> bool:
        """`is_safe` for paths that are the root or leave it (absolute, `..`): no shortcuts."""
        if self.ignore.is_ignored(full_path):
            return False
        if full_path.is_relative_to(self.root_dir) and self._passes_through_cycle(full_path):
            return False
        # `..` is resolved as the filesystem does (after following the links before it), not lexically: a/../b/link
        # is b/link, which must not pass as a path below a shared `a`. A link at the end keeps its own name.
        if full_path.is_symlink():
            full_path = full_path.parent.resolve() / full_path.name
        else:
            full_path = full_path.resolve()
        return self._is_safe(full_path)

    def propfind(self, subpath: Path = Path(), depth: int = 0) -> list[DAVResponse]:
        """
        Handle WebDAV PROPFIND request.
        Returns list of DAVResponse objects.
        """
        if self._is_junk(subpath):
            raise exc.NotFoundException(f"File or directory not found: {subpath}")

        # only safe subpaths are cached, so a hit needs no safety check
        cached = share_fs_cache.get_propfind(
            self.redis,
            self.cache_key,
            subpath=subpath.as_posix(),
            depth=depth,
        )
        if cached is not None:
            try:
                return [
                    resource for resource in self._dav_responses_from_cache(cached)
                    if not self._is_junk(Path(urllib.parse.unquote(resource.href.rstrip("/"))))
                ]
            except (KeyError, TypeError, ValueError):
                pass

        if self.ignore.is_ignored(self.root_dir / subpath):
            raise exc.NotFoundException(f"File or directory not found: {subpath}")
        if not self.is_safe(subpath):
            raise exc.NoPermissionsException()

        full_path = self.root_dir / subpath

        if not full_path.exists():
            raise exc.NotFoundException(f"File or directory not found: {subpath}")

        resources: list[DAVResponse] = []

        target_resource = self._build_resource_props(full_path, subpath)
        if target_resource:
            resources.append(target_resource)

        if depth == 1 and full_path.is_dir():
            for child_path in full_path.iterdir():
                if self._is_junk(child_path):
                    continue
                try:
                    child_stat = child_path.stat()
                except OSError:
                    continue
                if not self._is_safe(child_path, is_dir=stat_module.S_ISDIR(child_stat.st_mode)):
                    continue
                child_resource = self._build_resource_props(child_path, subpath, child_stat)
                if child_resource:
                    resources.append(child_resource)

        share_fs_cache.set_propfind(
            self.redis,
            self.cache_key,
            [self._dav_response_to_cache(resource) for resource in resources],
            subpath=subpath.as_posix(),
            depth=depth,
        )
        return resources

    @staticmethod
    def _dav_response_to_cache(resource: DAVResponse) -> dict[str, Any]:
        return {
            "href": resource.href,
            "propstats": [
                {
                    "props": [
                        {"name": prop.name, "value": prop.value}
                        for prop in propstat.props
                    ],
                    "status_code": propstat.status_code,
                    "status_text": propstat.status_text,
                }
                for propstat in resource.propstats
            ],
        }

    @staticmethod
    def _dav_responses_from_cache(resources: list[dict[str, Any]]) -> list[DAVResponse]:
        return [
            DAVResponse(
                href=resource["href"],
                propstats=[
                    DAVPropStat(
                        props=[DAVProp(name=prop["name"], value=prop["value"]) for prop in propstat["props"]],
                        status_code=propstat["status_code"],
                        status_text=propstat["status_text"],
                    )
                    for propstat in resource["propstats"]
                ],
            )
            for resource in resources
        ]

    def _build_resource_props(
        self, fs_path: Path, requested_subpath: Path, stat: os.stat_result | None = None,
    ) -> DAVResponse | None:
        """Build DAVResponse for a single file/directory; pass its `stat` when already known."""
        try:
            if stat is None:
                stat = fs_path.stat()
            is_dir = stat_module.S_ISDIR(stat.st_mode)

            try:
                if requested_subpath in (Path(), Path("/")):
                    rel = fs_path.relative_to(self.root_dir)
                else:
                    rel = fs_path.relative_to(self.root_dir / requested_subpath)
                href = rel.as_posix()
            except ValueError:
                href = fs_path.relative_to(self.root_dir).as_posix()

            if is_dir and not href.endswith('/'):
                href += '/'

            href = href.replace("./", "/")
            href = urllib.parse.quote(href, safe="/")

            props = [
                DAVProp("displayname", html.escape(fs_path.name)),
                DAVProp("getlastmodified", self._format_date(stat.st_mtime)),
            ]

            if stat_module.S_ISREG(stat.st_mode):
                props.append(DAVProp("getcontentlength", str(stat.st_size)))
                props.append(DAVProp("resourcetype", ""))
            elif is_dir:
                props.append(DAVProp("resourcetype", "<D:collection/>"))
                props.append(DAVProp("getcontentlength", "0"))

            propstat = DAVPropStat(props=props, status_code=200, status_text="OK")

            return DAVResponse(href=href, propstats=[propstat])

        except (OSError, ValueError):
            return None

    def _format_date(self, timestamp: float) -> str:
        """Format timestamp as RFC 1123 (HTTP-Date)"""
        dt = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        return dt.strftime("%a, %d %b %Y %H:%M:%S GMT")

    def get_file_info(self, subpath: Path) -> tuple[Path, os.stat_result] | None:
        """Return file path and stat if it's a safe, existing file."""
        if self._is_junk(subpath) or not self.is_safe(subpath):
            return None

        full_path = self.root_dir / subpath

        if full_path.is_file():
            try:
                stat = full_path.stat()
                return full_path, stat
            except OSError:
                return None

        return None

    def walk_contents(self, subpath: Path = Path()) -> Iterator[tuple[Path, bool]]:
        """
        Recursively yield (relative_path, is_dir) for all safe items, sorted within each folder.

        Symlinked folders are followed, as browse and WebDAV do, so a folder reachable twice is
        listed twice. A link back to a folder on its own path (a cycle) is not followed.
        """
        if self._is_junk(subpath) or subpath.is_absolute() or ".." in subpath.parts:
            return iter(())

        # only safe subpaths are cached, so a hit needs no safety check
        cached = share_fs_cache.get_walk(
            self.redis,
            self.cache_key,
            subpath=subpath.as_posix(),
        )
        if cached is not None:
            try:
                items = [
                    (Path(item["rel_path"]), item["is_dir"])
                    for item in cached
                    if not self._is_junk(Path(item["rel_path"]))
                ]
                return iter(items)
            except (KeyError, TypeError, ValueError):
                pass

        if not self.is_safe(subpath):
            return iter(())

        # not resolved: items through a symlinked start folder keep the link's path, as browse shows them
        full_start_path = self.root_dir / subpath
        items: list[tuple[Path, bool]] = []

        if full_start_path.is_file():
            items.append((subpath, False))
        elif full_start_path.is_dir():
            # real paths of the folders above each walked folder: following a link to any of them loops
            ancestors: dict[str, frozenset[str]] = {str(full_start_path): frozenset({os.path.realpath(full_start_path)})}
            for root, dirs, files in os.walk(full_start_path, followlinks=True):
                root_path = Path(root)
                above = ancestors.pop(root, frozenset())
                kept = []
                for d in sorted(dirs):
                    # an unsafe directory has no safe descendants, so don't descend into it
                    if self._is_junk(root_path / d) or not self._is_safe(root_path / d, is_dir=True):
                        continue
                    real = os.path.realpath(root_path / d)
                    if real in above:
                        continue
                    ancestors[str(root_path / d)] = above | {real}
                    kept.append(d)
                dirs[:] = kept
                files.sort()

                for d in dirs:
                    dir_abs = root_path / d
                    try:
                        items.append((dir_abs.relative_to(self.root_dir), True))
                    except ValueError:
                        continue

                for f in files:
                    file_abs = root_path / f
                    try:
                        file_rel = file_abs.relative_to(self.root_dir)
                        if self._is_junk(file_abs) or not self._is_safe(file_abs, is_dir=False):
                            continue
                        items.append((file_rel, False))
                    except ValueError:
                        continue

        share_fs_cache.set_walk(
            self.redis,
            self.cache_key,
            [{"rel_path": path.as_posix(), "is_dir": is_dir} for path, is_dir in items],
            subpath=subpath.as_posix(),
        )
        return iter(items)
