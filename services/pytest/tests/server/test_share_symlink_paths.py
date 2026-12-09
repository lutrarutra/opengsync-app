"""Symlinked share paths and data paths are seen from the link's side (docs/file-share.md#symlinks).

A shared or linked symlink is stored, listed and served under its own path, never its target's, by every route:
the Data tab, share links (browse, rclone/wget, WebDAV) and zip downloads. Downloads get the target's content.
Real paths are still checked to stay inside the share root: a link retargeted outside after it was added exposes
nothing, not even the plain files below a linked folder.

Escapes in general are in test_share_root_abuse.py, cycles in test_share_symlink_cycles.py.

    tmp/outside/                    not in the share
      secret.txt                    SECRET
    share/                          <- share_root
      raw/
        sample.txt                  SAMPLE
        run1/
          report.html               REPORT
          sub/child.txt             CHILD
      links/
        run1        -> ../raw/run1
        sample.txt  -> ../raw/sample.txt
        out         -> tmp/outside
        root        -> ..           the share root itself
"""
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

import pytest
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, queries as Q, categories as C

from server.core import config
from server.utils import share_zip
from server.utils.file_browser import resolve_share_path
from server.utils.shared_file_browser import SharedFileBrowser

from ..db.create_units import create_project
from ._http import auth, get, post_form

SECRET = "TOP-SECRET-CONTENT"
SAMPLE = "SAMPLE-CONTENT"
REPORT = "<html>REPORT-CONTENT</html>"
CHILD = "CHILD-CONTENT"
ZIP_HEADERS = {"X-Archive-Support": "zip", "Depth": "1"}


def _location(location: str) -> str:
    """An nginx location as nginx reads it: decoded, with slashes merged (x_accel_redirect leaves `//`)."""
    return re.sub("/+", "/", unquote(location))


@dataclass(frozen=True)
class Layout:
    tmp: Path
    root: Path


@pytest.fixture
def layout(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    """Requests `client` so the app config exists before share_root is patched."""
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "secret.txt").write_text(SECRET)

    root = tmp_path / "share"
    (root / "raw" / "run1" / "sub").mkdir(parents=True)
    (root / "raw" / "sample.txt").write_text(SAMPLE)
    (root / "raw" / "run1" / "report.html").write_text(REPORT)
    (root / "raw" / "run1" / "sub" / "child.txt").write_text(CHILD)
    (root / "links").mkdir()
    (root / "links" / "run1").symlink_to("../raw/run1", target_is_directory=True)
    (root / "links" / "sample.txt").symlink_to("../raw/sample.txt")
    (root / "links" / "out").symlink_to(tmp_path / "outside", target_is_directory=True)
    (root / "links" / "root").symlink_to("..", target_is_directory=True)

    monkeypatch.setattr(config.settings.app_config, "share_root", str(root))
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    return Layout(tmp=tmp_path, root=root)


def _browser(layout: Layout, *paths: str) -> SharedFileBrowser:
    return SharedFileBrowser(layout.root, list(paths), cache_key=f"symlink-test:{'|'.join(paths)}")


def _retarget_outside(layout: Layout) -> None:
    """links/run1 now points out of the share, at a folder with the same layout."""
    (layout.tmp / "outside" / "sub").mkdir()
    (layout.tmp / "outside" / "sub" / "child.txt").write_text(SECRET)
    link = layout.root / "links" / "run1"
    link.unlink()
    link.symlink_to(layout.tmp / "outside", target_is_directory=True)


# ── SharedFileBrowser ──────────────────────────────────────────────────────


def test_a_linked_folder_is_listed_under_the_link(layout: Layout):
    browser = _browser(layout, "links/run1")
    assert browser.shared_paths == [layout.root / "links" / "run1"]

    [row] = browser.list_roots()
    assert row.rel_path == Path("links/run1") and row.is_dir

    contents = {p.rel_path for p in browser.list_contents(Path("links/run1"))}
    assert contents == {Path("links/run1/report.html"), Path("links/run1/sub")}
    assert {p.rel_path for p in browser.list_contents(Path("links/run1/sub"))} == {Path("links/run1/sub/child.txt")}


def test_files_below_a_linked_folder_are_served_with_the_targets_content(layout: Layout):
    browser = _browser(layout, "links/run1")
    file = browser.get_file(Path("links/run1/sub/child.txt"))
    # the link's path, which nginx opens and follows
    assert file == layout.root / "links" / "run1" / "sub" / "child.txt"
    assert file.read_text() == CHILD


def test_a_linked_file_is_listed_and_served_under_the_link(layout: Layout):
    browser = _browser(layout, "links/sample.txt")
    [row] = browser.list_roots()
    assert row.rel_path == Path("links/sample.txt") and not row.is_dir
    file = browser.get_file(Path("links/sample.txt"))
    assert file == layout.root / "links" / "sample.txt"
    assert file.read_text() == SAMPLE


def test_the_target_is_not_shared_under_its_own_path(layout: Layout):
    browser = _browser(layout, "links/run1", "links/sample.txt")
    for path in ("raw", "raw/run1", "raw/run1/report.html", "raw/run1/sub/child.txt", "raw/sample.txt"):
        assert not browser.is_safe(Path(path)), path
    assert browser.get_file(Path("raw/run1/report.html")) is None
    assert browser.get_file(Path("raw/sample.txt")) is None
    assert browser.list_contents(Path("raw/run1")) == []


def test_paths_stored_as_the_target_keep_working(layout: Layout):
    """Share links and API data paths stored before links were kept hold the target's path."""
    browser = _browser(layout, "raw/run1")
    [row] = browser.list_roots()
    assert row.rel_path == Path("raw/run1")
    assert browser.get_file(Path("raw/run1/sub/child.txt")).read_text() == CHILD
    assert browser.get_file(Path("links/run1/sub/child.txt")) is None


def test_walk_keeps_the_link_path(layout: Layout):
    items = list(_browser(layout, "links/run1").walk_contents(Path("links/run1")))
    assert sorted(items) == [
        (Path("links/run1/report.html"), False),
        (Path("links/run1/sub"), True),
        (Path("links/run1/sub/child.txt"), False),
    ]


def test_zip_names_and_locations_use_the_link_path(layout: Layout):
    manifest = share_zip.build_manifest(_browser(layout, "links/run1", "links/sample.txt"))
    assert manifest is not None
    files = {}
    for line in manifest.body.splitlines():
        _, size, location, name = line.split(" ", 3)
        if location != "@directory":
            files[name] = _location(location)
    assert files == {
        "run1/report.html": "/nginx-share/links/run1/report.html",
        "run1/sub/child.txt": "/nginx-share/links/run1/sub/child.txt",
        "sample.txt": "/nginx-share/links/sample.txt",
    }


def test_propfind_hrefs_use_the_link_path(layout: Layout):
    browser = _browser(layout, "links/run1")
    # children are relative to the requested folder
    links = {resource.href for resource in browser.propfind(Path("links"), depth=1)}
    assert "run1/" in links and not any("raw" in href for href in links)
    run = {resource.href for resource in browser.propfind(Path("links/run1"), depth=1)}
    assert {"report.html", "sub/"} <= run and not any("raw" in href for href in run)


# ── real paths are still checked ─────────────────────────────────────────────


def test_a_linked_folder_retargeted_outside_exposes_nothing(layout: Layout):
    browser = _browser(layout, "links/run1")
    assert browser.get_file(Path("links/run1/sub/child.txt"), use_cache=False) is not None  # control

    _retarget_outside(layout)
    browser = _browser(layout, "links/run1")
    assert browser.list_roots() == []
    assert browser.list_contents(Path("links/run1")) == []
    # plain files below the link: their own path is no link, their real path is outside
    for path in ("links/run1/secret.txt", "links/run1/sub/child.txt", "links/run1/sub"):
        assert not browser.is_safe(Path(path)), path
        assert browser.get_file(Path(path), use_cache=False) is None, path
    assert list(browser.walk_contents(Path("links/run1"))) == []
    assert share_zip.build_manifest(browser) is None


def test_a_shared_folder_below_a_link_out_of_the_share_exposes_nothing(layout: Layout):
    (layout.tmp / "outside" / "sub").mkdir()
    (layout.tmp / "outside" / "sub" / "secret.txt").write_text(SECRET)
    browser = _browser(layout, "links/out/sub")
    assert browser.list_roots() == []
    assert not browser.is_safe(Path("links/out/sub"))
    assert browser.get_file(Path("links/out/sub/secret.txt"), use_cache=False) is None
    assert share_zip.build_manifest(browser) is None


def test_a_link_to_the_share_root_is_not_followed(layout: Layout):
    browser = _browser(layout, "links/root")
    assert browser.list_roots() == []
    assert browser.get_file(Path("links/root/raw/sample.txt")) is None
    assert share_zip.build_manifest(browser) is None


def test_dotdot_after_a_folder_is_resolved_like_the_filesystem(layout: Layout):
    """raw/run1/../../links/sample.txt is links/sample.txt, which is not below the shared raw/run1, even though the
    unresolved path starts with raw/run1."""
    browser = _browser(layout, "raw/run1")
    assert not browser.is_safe(Path("raw/run1/../../links/sample.txt"))
    assert browser.get_file(Path("raw/run1/../../links/sample.txt"), use_cache=False) is None
    assert browser.is_safe(Path("raw/run1/sub/../report.html"))  # control


# ── storing share paths (share links, admin share editor) ────────────────────


@pytest.mark.parametrize("path,stored", [
    pytest.param("links/run1", "links/run1", id="folder-link"),
    pytest.param("links/sample.txt", "links/sample.txt", id="file-link"),
    pytest.param("links/run1/sub", "links/run1/sub", id="below-a-link"),
    pytest.param("links/./run1/", "links/run1", id="normalized"),
    pytest.param("raw/run1", "raw/run1", id="plain"),
    # `..` as the filesystem reads it: after the link it is the target's parent
    pytest.param("links/run1/../sample.txt", "raw/sample.txt", id="dotdot-after-link"),
    pytest.param("raw/../links/run1", "links/run1", id="dotdot-keeps-final-link"),
])
def test_resolve_share_path_keeps_links(layout: Layout, path: str, stored: str):
    assert resolve_share_path(str(layout.root), path) == stored


@pytest.mark.parametrize("path,error", [
    pytest.param("links/out", "outside of share root", id="link-out"),
    pytest.param("links/out/secret.txt", "outside of share root", id="below-link-out"),
    pytest.param("links/root", "share root itself", id="link-to-root"),
    pytest.param("links/run1/../../..", "outside of share root", id="dotdot-out"),
])
def test_resolve_share_path_still_checks_the_real_path(layout: Layout, path: str, error: str):
    with pytest.raises(ValueError, match=error):
        resolve_share_path(str(layout.root), path)


def test_share_path_action_stores_the_link_path(
    client: TestClient, session: SyncSession, bioinformatician: models.User, bioinformatician_token: str,
    fake_mailer, layout: Layout,
):
    response = post_form(client, "/htmx/files/share-path", {
        "paths-0-path": "links/run1",
        "paths-1-path": "links/sample.txt",
        "recipients-0-email": "someone@example.com",
        "time_valid_min": str(60 * 24),
    }, token=bioinformatician_token)
    assert response.status_code in (200, 204), response.text[:500]
    session.expire_all()
    [token] = session.get_all(Q.share_token.select(owner_id=bioinformatician.id), limit=None)
    assert sorted(p.path for p in token.paths) == ["links/run1", "links/sample.txt"]


# ── share-link routes ────────────────────────────────────────────────────────


@pytest.fixture
def share_link(session: SyncSession, user: models.User, layout: Layout) -> str:
    token = session.save(
        Q.share_token.create(owner=user, time_valid_min=60, paths=["links/run1", "links/sample.txt"]), flush=True,
    )
    session.commit()
    return token.uuid


FILE_ROUTES = [
    pytest.param("GET", "/api/shares/browse/{token}/{path}", id="browse"),
    pytest.param("GET", "/api/shares/rclone/{token}/{path}", id="rclone"),
    pytest.param("GET", "/files/share/browse/{token}/{path}", id="page"),
    pytest.param("GET", "/api/webdav/{token}/{path}", id="webdav-get"),
]
LIST_ROUTES = [
    pytest.param("GET", "/api/shares/browse/{token}/{path}", id="browse"),
    pytest.param("GET", "/api/shares/rclone/{token}/{path}", id="rclone"),
    pytest.param("GET", "/files/share/browse/{token}/entries/{path}", id="entries"),
    pytest.param("PROPFIND", "/api/webdav/{token}/{path}", id="webdav-propfind"),
]


def _request(client: TestClient, method: str, route: str, token: str, path: str):
    return client.request(method, route.format(token=token, path=quote(path)), headers=ZIP_HEADERS)


@pytest.mark.parametrize("method,route", FILE_ROUTES)
@pytest.mark.parametrize("path,content", [
    pytest.param("links/run1/sub/child.txt", CHILD, id="below-folder-link"),
    pytest.param("links/sample.txt", SAMPLE, id="file-link"),
])
def test_every_download_route_serves_the_target_under_the_link(
    client: TestClient, share_link: str, method: str, route: str, path: str, content: str,
):
    response = _request(client, method, route, share_link, path)
    assert response.status_code == 200, response.text[:500]
    assert response.text == content


@pytest.mark.parametrize("method,route", FILE_ROUTES)
@pytest.mark.parametrize("path", ["raw/run1/sub/child.txt", "raw/sample.txt"])
def test_no_download_route_serves_the_target_under_its_own_path(
    client: TestClient, share_link: str, method: str, route: str, path: str,
):
    response = _request(client, method, route, share_link, path)
    # the page route answers any path with the browser page, whose entries are loaded from "entries"
    if not route.startswith("/files/share/browse/"):
        assert response.status_code in (403, 404), response.text[:500]
    assert CHILD not in response.text and SAMPLE not in response.text


@pytest.mark.parametrize("method,route", LIST_ROUTES)
def test_every_listing_route_shows_the_link(client: TestClient, share_link: str, method: str, route: str):
    links = _request(client, method, route, share_link, "links")
    assert links.status_code in (200, 207), links.text[:500]
    assert "run1" in links.text and "sample.txt" in links.text
    run = _request(client, method, route, share_link, "links/run1")
    assert run.status_code in (200, 207), run.text[:500]
    assert "report.html" in run.text
    # the top level leads to links/, not raw/
    top = _request(client, method, route, share_link, "")
    assert "links" in top.text and "raw/" not in top.text and ">raw<" not in top.text


def test_zip_route_uses_the_link_path(client: TestClient, share_link: str):
    response = client.get(f"/api/shares/zip/{share_link}", headers=ZIP_HEADERS)
    assert response.status_code == 200, response.text[:500]
    locations = [_location(line.split(" ", 3)[2]) for line in response.text.splitlines() if "@directory" not in line]
    assert sorted(locations) == [
        "/nginx-share/links/run1/report.html",
        "/nginx-share/links/run1/sub/child.txt",
        "/nginx-share/links/sample.txt",
    ]
    folder = client.get(f"/api/shares/zip/{share_link}/links/run1", headers=ZIP_HEADERS)
    assert folder.status_code == 200 and "run1/sub/child.txt" in folder.text


# ── Data tab ────────────────────────────────────────────────────────────────


@pytest.fixture
def project(session: SyncSession, user: models.User, layout: Layout) -> models.Project:
    project = create_project(session, user)
    session.commit()
    return project


def _data_paths(session: SyncSession, project: models.Project) -> list[str]:
    session.expire_all()
    return sorted(dp.path for dp in session.get_all(Q.data_path.select(project_id=project.id), limit=None))


def _manage_data(client: TestClient, project: models.Project, token: str, *add: str):
    return post_form(
        client, f"/htmx/projects/{project.id}/data_paths", {f"add-{i}": path for i, path in enumerate(add)}, token, htmx=True,
    )


def test_data_tab_picker_stores_shows_and_serves_the_link(
    client: TestClient, session: SyncSession, project: models.Project, bioinformatician_token: str, user_token: str,
):
    assert _manage_data(client, project, bioinformatician_token, "links/run1", "links/sample.txt").status_code == 204
    assert _data_paths(session, project) == ["links/run1", "links/sample.txt"]

    # the top level groups both under links/, which lists them
    root = get(client, f"/htmx/projects/{project.id}/browse", bioinformatician_token)
    assert root.status_code == 200
    assert "links" in root.text and "raw" not in root.text
    links = get(client, f"/htmx/projects/{project.id}/browse/links", bioinformatician_token)
    assert "links/run1" in links.text and "links/sample.txt" in links.text
    # the rows match their data paths: highlighted, and removable by data assigners
    assert links.text.count("browser-data-path") == 2
    assert "Remove from project" in links.text

    listing = get(client, f"/htmx/projects/{project.id}/browse/links/run1", user_token)
    assert "report.html" in listing.text

    served = get(client, f"/htmx/projects/{project.id}/files/links/run1/report.html", user_token)
    assert served.status_code == 200 and served.text == REPORT
    assert get(client, f"/htmx/projects/{project.id}/files/raw/run1/report.html", user_token).status_code == 404


def test_data_tab_hands_nginx_the_link_path_in_prod(
    client: TestClient, session: SyncSession, project: models.Project, user_token: str, monkeypatch: pytest.MonkeyPatch,
):
    session.save(Q.data_path.create(path="links/run1", type=C.DataPathType.DIRECTORY, project=project), flush=True)
    session.commit()
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "prod")
    response = get(client, f"/htmx/projects/{project.id}/files/links/run1/report.html", user_token)
    assert response.status_code == 200
    assert _location(response.headers["x-accel-redirect"]) == "/nginx-share/links/run1/report.html"


def test_data_tab_hides_a_link_retargeted_outside(
    client: TestClient, session: SyncSession, project: models.Project, user_token: str, layout: Layout,
):
    session.save(Q.data_path.create(path="links/run1", type=C.DataPathType.DIRECTORY, project=project), flush=True)
    session.commit()
    assert get(client, f"/htmx/projects/{project.id}/files/links/run1/sub/child.txt", user_token).text == CHILD  # control

    _retarget_outside(layout)
    for path in ("links/run1/sub/child.txt", "links/run1/secret.txt"):
        response = get(client, f"/htmx/projects/{project.id}/files/{path}", user_token)
        assert response.status_code in (403, 404), path
        assert SECRET not in response.text
    listing = get(client, f"/htmx/projects/{project.id}/browse/links/run1", user_token)
    assert SECRET not in listing.text and "secret.txt" not in listing.text


# ── API ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def share_mapping(layout: Layout, monkeypatch: pytest.MonkeyPatch) -> None:
    # host path prefix -> share-root-relative key; the host path is the share itself here, so its links exist
    monkeypatch.setattr(config.settings.app_config, "share_path_mapping", {"links": (layout.root / "links").as_posix()})


def _add_data_path(client: TestClient, token: str, project: models.Project, path: str):
    return client.post("/api/shares/add-data_path", json={"path": path, "project_id": project.id}, headers=auth(token))


@pytest.mark.parametrize("name", ["run1", "sample.txt"])
def test_api_stores_the_link_path(
    client: TestClient, session: SyncSession, project: models.Project, bioinformatician_token: str,
    layout: Layout, share_mapping, name: str,
):
    response = _add_data_path(client, bioinformatician_token, project, (layout.root / "links" / name).as_posix())
    assert response.status_code == 200, response.text
    assert _data_paths(session, project) == [f"links/{name}"]


@pytest.mark.parametrize("name", ["out", "out/secret.txt", "root"])
def test_api_refuses_links_out_of_the_share(
    client: TestClient, session: SyncSession, project: models.Project, bioinformatician_token: str,
    layout: Layout, share_mapping, name: str,
):
    response = _add_data_path(client, bioinformatician_token, project, (layout.root / "links" / name).as_posix())
    assert response.status_code in (400, 404), response.text
    assert _data_paths(session, project) == []
