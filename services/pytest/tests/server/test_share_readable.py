"""Files the download service may not read (docs/file-share.md#unreadable-files).

In prod the share mount is sshfs: only opening a file tells whether nginx can serve it (server/core/file_access.py).
Tests run as root, which reads anything, so they refuse chosen names by patching `file_access.permission_denied`.

    share/                      <- share_root
      shared/                   <- the token's and the project's path
        report.txt
        locked.txt              refused when patched
        nested/child.txt
"""
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from opengsync_db import SyncSession, actions, models, queries as Q, categories as C

from server.core import config, file_access
from server.utils import share_readable

from ..db.create_units import create_library, create_project, create_sample, create_seq_request
from ._http import auth, get

ZIP_HEADERS = {"X-Archive-Support": "zip"}
HTML = {"Accept": "text/html,application/xhtml+xml"}


@pytest.fixture
def share_root(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Requests `client` so the app config exists before share_root is patched."""
    root = tmp_path / "share"
    (root / "shared" / "nested").mkdir(parents=True)
    (root / "shared" / "report.txt").write_text("report")
    (root / "shared" / "locked.txt").write_text("locked")
    (root / "shared" / "nested" / "child.txt").write_text("child")
    monkeypatch.setattr(config.settings.app_config, "share_root", str(root))
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    return root


def _deny(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    real = file_access.permission_denied
    monkeypatch.setattr(file_access, "permission_denied", lambda path: Path(path).name in names or real(path))


@pytest.fixture
def token(session: SyncSession, user: models.User, share_root: Path) -> models.ShareToken:
    token = session.save(Q.share_token.create(owner=user, time_valid_min=60, paths=["shared"]), flush=True)
    session.commit()
    return token


# ── the open check ──────────────────────────────────────────────────────────


@pytest.mark.skipif(os.geteuid() == 0, reason="root may open any file")
def test_permission_denied_opens_the_file(tmp_path: Path):
    readable, locked = tmp_path / "readable.txt", tmp_path / "locked.txt"
    readable.write_text("x")
    locked.write_text("x")
    locked.chmod(0o000)
    try:
        assert not file_access.permission_denied(readable)
        assert file_access.permission_denied(locked)
        assert not file_access.permission_denied(tmp_path / "missing.txt"), "missing is not a permission problem"
        assert file_access.denied([readable, locked, tmp_path]) == [locked]
    finally:
        locked.chmod(0o600)


def test_check_data_paths_opens_only_the_shared_paths(share_root: Path, monkeypatch: pytest.MonkeyPatch):
    opened: list[str] = []
    real = file_access.permission_denied
    monkeypatch.setattr(file_access, "permission_denied", lambda path: opened.append(Path(path).name) or Path(path).name == "locked.txt" or real(path))

    check = share_readable.check_data_paths(share_root, ["shared/locked.txt", "shared/nested", "gone"])
    assert check.unreadable == ["shared/locked.txt"]
    assert check.missing == ["gone"]
    assert check.checked == 2 and not check.ok
    assert sorted(opened) == ["locked.txt", "nested"], "contents are not walked"

    # a shared path inside another one is checked through that one
    opened.clear()
    assert share_readable.check_data_paths(share_root, ["shared", "shared/locked.txt"]).ok
    assert opened == ["shared"]


# ── single downloads ────────────────────────────────────────────────────────


def test_unreadable_file_download_explains_instead_of_nginx_403(
    client: TestClient, token: models.ShareToken, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "prod")
    _deny(monkeypatch, "locked.txt")
    url = f"/api/shares/browse/{token.uuid}/shared/locked.txt"

    page = client.get(url, headers=HTML)
    assert page.status_code == 403
    assert "x-accel-redirect" not in page.headers
    assert "&#39;locked.txt&#39; cannot be downloaded" in page.text or "'locked.txt' cannot be downloaded" in page.text
    assert f'/api/shares/browse/{token.uuid}/shared">&larr; Back to the folder' in page.text

    plain = client.get(url)
    assert plain.status_code == 403
    assert "cannot be downloaded" in plain.json()["detail"]

    readable = client.get(f"/api/shares/browse/{token.uuid}/shared/report.txt")
    assert readable.status_code == 200
    assert readable.headers["x-accel-redirect"].endswith("/shared/report.txt")


def test_unreadable_file_over_webdav_and_rclone(client: TestClient, token: models.ShareToken, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "prod")
    _deny(monkeypatch, "locked.txt")
    for url in (f"/api/webdav/{token.uuid}/shared/locked.txt", f"/api/shares/rclone/{token.uuid}/shared/locked.txt"):
        response = client.get(url)
        assert response.status_code == 403, url
        assert "x-accel-redirect" not in response.headers
        assert "cannot be downloaded" in response.json()["detail"]


# ── zip ─────────────────────────────────────────────────────────────────────


def test_zip_opens_only_the_paths_it_starts_from(
    client: TestClient, token: models.ShareToken, monkeypatch: pytest.MonkeyPatch,
):
    opened: list[str] = []
    real = file_access.permission_denied
    monkeypatch.setattr(file_access, "permission_denied", lambda path: opened.append(Path(path).name) or Path(path).name == "nested" or real(path))

    whole = client.get(f"/api/shares/zip/{token.uuid}", headers=ZIP_HEADERS)
    assert whole.status_code == 200, "an unreadable folder below the shared path is not checked"
    assert opened == ["shared"]

    refused = client.get(f"/api/shares/zip/{token.uuid}/shared/nested", headers=ZIP_HEADERS)
    assert refused.status_code == 403
    assert "x-archive-files" not in refused.headers
    assert refused.json()["files"] == ["shared/nested"]

    page = client.get(f"/api/shares/zip/{token.uuid}/shared/nested", headers={**ZIP_HEADERS, **HTML})
    assert page.status_code == 403
    assert "shared/nested" in page.text and "Back to the folder" in page.text


# ── releasing data ──────────────────────────────────────────────────────────


def _project_with_data(session: SyncSession, user: models.User) -> models.Project:
    project = create_project(session, user)
    seq_request = create_seq_request(session, user)
    library = create_library(session, user, seq_request)
    library.status = C.LibraryStatus.SEQUENCED
    sample = create_sample(session, user, project)
    actions.link_sample_library(session, sample.id, library.id)
    session.save(Q.data_path.create(path="shared", type=C.DataPathType.DIRECTORY, project=project))
    session.commit()
    return project


def test_share_form_check_lists_unreadable_paths(
    client: TestClient, session: SyncSession, user, share_root: Path, bioinformatician_token: str, user_token: str,
    monkeypatch: pytest.MonkeyPatch,
):
    project = _project_with_data(session, user)
    url = f"/htmx/projects/{project.id}/share-data/check"

    form = get(client, f"/htmx/projects/{project.id}/share-data", bioinformatician_token)
    assert url in form.text, "the form loads the check"

    ok = get(client, url, bioinformatician_token, htmx=True)
    assert ok.status_code == 200
    assert 'data-unreadable="0"' in ok.text
    assert "All 1 shared path(s) can be read" in ok.text

    _deny(monkeypatch, "shared")
    refused = get(client, url, bioinformatician_token, htmx=True)
    assert 'data-unreadable="1"' in refused.text
    assert "<code>shared</code>" in refused.text

    assert get(client, url, user_token, htmx=True).status_code == 403


def test_release_api_refuses_unreadable_files_unless_allowed(
    client: TestClient, session: SyncSession, user, share_root: Path, bioinformatician_token: str,
    monkeypatch: pytest.MonkeyPatch,
):
    project = _project_with_data(session, user)
    _deny(monkeypatch, "shared")
    body = {"project_id": project.id, "internal_access": False, "time_valid_min": 60, "recipients": ["customer@example.com"]}

    refused = client.post("/api/shares/release-project_data", json=body, headers=auth(bioinformatician_token))
    assert refused.status_code == 400
    assert refused.json()["detail"].endswith("Not readable: shared")
    session.expire_all()
    assert session.get_one(Q.project.select(id=project.id)).share_token is None, "nothing released"

    allowed = client.post(
        "/api/shares/release-project_data", json={**body, "allow_unreadable": True}, headers=auth(bioinformatician_token),
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["unreadable"] == ["shared"]
