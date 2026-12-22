"""LibraryCancelWorkflow: select libraries, choose a status and comment, review, save."""
import json
import re
import uuid
from html import unescape

import pytest
import sqlalchemy as sa
from redis import Redis

from opengsync_db import SyncSession, actions, categories as C, models

from ...db.create_units import create_library, create_project, create_sample, create_seq_request
from .._http import OpenGSyncTestClient, assert_flash, assert_form_invalid, assert_htmx_redirect, get, post_form

PREFIX = "/htmx/workflows/library-cancel"
LB, RQ, PJ = C.LibraryStatus, C.SeqRequestStatus, C.ProjectStatus


def _request(session: SyncSession, user, *statuses: C.LibraryStatus, status: C.SeqRequestStatus = RQ.PREPARED):
    seq_request, project = create_seq_request(session, user), create_project(session, user)
    seq_request.status, project.status = status, PJ.PROCESSING
    libraries = []
    for library_status in statuses:
        library = create_library(session, user, seq_request)
        library.status = library_status
        actions.link_sample_library(session, create_sample(session, user, project).id, library.id)
        libraries.append(library)
    session.commit()
    return seq_request, project, libraries


def _params(seq_request=None) -> dict:
    params: dict = {"uuid": str(uuid.uuid4())}
    if seq_request is not None:
        params["seq_request_id"] = seq_request.id
    return params


def _select(client, token, params, libraries):
    return post_form(
        client, f"{PREFIX}/select-libraries", {"selected_library_ids": json.dumps([library.id for library in libraries])},
        token=token, params=params,
    )


def _status(client, token, params, status, comment=""):
    return post_form(client, f"{PREFIX}/cancel-status", {"status": str(status.id), "comment": comment}, token=token, params=params)


def _confirm(client, token, params):
    return post_form(client, f"{PREFIX}/confirm", {}, token=token, params=params)


def _review(client, token, params, libraries, status, comment=""):
    assert _select(client, token, params, libraries).status_code == 200
    response = _status(client, token, params, status, comment)
    assert response.status_code == 200
    return unescape(response.text)


def _comments(session: SyncSession) -> list[tuple[int | None, str]]:
    return sorted((c.seq_request_id, c.text) for c in session.scalars(sa.select(models.Comment)))


def test_begin(client: OpenGSyncTestClient, session: SyncSession, user, user_token: str, insider_token: str):
    seq_request, _, _ = _request(session, user, LB.POOLED)
    assert get(client, f"{PREFIX}/begin", user_token, params={"seq_request_id": seq_request.id}).status_code == 403
    assert get(client, f"{PREFIX}/begin", user_token).status_code == 403
    assert get(client, f"{PREFIX}/begin", insider_token, params={"seq_request_id": 999999}).status_code == 404

    page = get(client, f"{PREFIX}/begin", insider_token, params={"seq_request_id": seq_request.id})
    assert page.status_code == 200
    assert f"seq_request_id={seq_request.id}" in page.text
    assert get(client, f"{PREFIX}/begin", insider_token).status_code == 200


def test_table_starts_with_pooled_libraries(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str):
    seq_request, _, [pooled, stored] = _request(session, user, LB.POOLED, LB.STORED)
    page = get(client, f"{PREFIX}/begin", insider_token, params={"seq_request_id": seq_request.id})
    match = re.search(r'hx-get="([^"]*render-table-page[^"]*)"', page.text)
    assert match is not None
    table = get(client, unescape(match.group(1)), insider_token, htmx=True)
    assert table.status_code == 200
    assert f'id="library-row-{pooled.id}"' in table.text
    assert f'id="library-row-{stored.id}"' not in table.text


def test_cancel_all_libraries_of_a_request(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str):
    seq_request, project, libraries = _request(session, user, LB.POOLED, LB.POOLED)
    params = _params(seq_request)
    review = _review(client, insider_token, params, libraries, LB.REJECTED, "Contaminated <pool>")
    assert "all libraries of the request are failed, rejected or archived" in review
    assert "Contaminated <pool>" in review
    session.expire_all()
    assert [library.status for library in libraries] == [LB.POOLED, LB.POOLED]  # nothing saved yet
    assert _comments(session) == []

    response = _confirm(client, insider_token, params)
    assert_htmx_redirect(response, f"/seq_requests/{seq_request.id}")
    assert_flash(response, "2 libraries rejected, 1 request archived.", "success")
    session.expire_all()
    assert [library.status for library in libraries] == [LB.REJECTED, LB.REJECTED]
    assert (seq_request.status, project.status) == (RQ.ARCHIVED, PJ.PROCESSING)
    assert _comments(session) == [(seq_request.id, "Contaminated <pool>")]
    [run] = session.scalars(sa.select(models.OperationRun).where(models.OperationRun.operation == "library.cancel")).all()
    assert run.comment == "Contaminated <pool>" and run.actor_id is not None

    assert Redis(connection_pool=client.app.state.redis_pool).keys(f"LibraryCancelWorkflow:{params['uuid']}:*") == []
    assert _confirm(client, insider_token, params).status_code == 400  # submitted twice
    assert len(_comments(session)) == 1


def test_rest_shared_completes_request_and_project(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str):
    seq_request, project, [pooled, _] = _request(session, user, LB.POOLED, LB.SHARED)
    params = _params(seq_request)
    _review(client, insider_token, params, [pooled], LB.FAILED)
    assert_flash(_confirm(client, insider_token, params), "1 library failed.", "success")
    session.expire_all()
    assert (seq_request.status, project.status) == (RQ.FINISHED, PJ.DELIVERED)
    assert _comments(session) == []


def test_without_context_comments_every_request_once(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str):
    request_a, _, libraries_a = _request(session, user, LB.POOLED, LB.POOLED)
    request_b, _, [b1, b2] = _request(session, user, LB.POOLED, LB.POOLED)
    params = _params()
    review = _review(client, insider_token, params, [*libraries_a, b1], LB.ARCHIVED, "No reads")
    assert "Added to 2 requests" in review
    assert "3 of these were never sequenced" in review
    assert_htmx_redirect(_confirm(client, insider_token, params), "/")
    session.expire_all()
    assert _comments(session) == sorted([(request_a.id, "No reads"), (request_b.id, "No reads")])
    assert (request_a.status, request_b.status, b2.status) == (RQ.ARCHIVED, RQ.PREPARED, LB.POOLED)


def test_selection_is_checked(
    client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str, admin_token: str,
):
    seq_request, _, [pooled, sequenced] = _request(session, user, LB.POOLED, LB.SEQUENCED)
    _, _, [foreign] = _request(session, user, LB.POOLED)
    params = _params(seq_request)
    assert_form_invalid(_select(client, insider_token, params, []), "Please select at least one item.")
    assert_form_invalid(_select(client, insider_token, params, [pooled, foreign]), "do not belong to this request")
    assert_form_invalid(_select(client, insider_token, params, [pooled, sequenced]), "Only admins can edit sequenced libraries")
    assert _select(client, admin_token, params, [pooled, sequenced]).status_code == 200


@pytest.mark.parametrize("data, message", [
    ({"status": "", "comment": ""}, "New Status is required"),
    ({"status": str(LB.SHARED.id), "comment": ""}, "Choose one of the listed statuses."),
    ({"status": str(LB.FAILED.id), "comment": "x" * 513}, "512"),
])
def test_status_is_checked(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str, data, message):
    seq_request, _, libraries = _request(session, user, LB.POOLED)
    params = _params(seq_request)
    _select(client, insider_token, params, libraries)
    assert_form_invalid(post_form(client, f"{PREFIX}/cancel-status", data, token=insider_token, params=params), message)


def test_steps_need_a_running_workflow(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str):
    seq_request, _, _ = _request(session, user, LB.POOLED)
    params = _params(seq_request)
    assert _status(client, insider_token, params, LB.FAILED).status_code == 400
    assert _confirm(client, insider_token, params).status_code == 400
    assert get(client, f"{PREFIX}/select-libraries", insider_token, params=params).status_code == 400


def test_back_keeps_the_input(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str):
    seq_request, _, libraries = _request(session, user, LB.POOLED, LB.POOLED)
    params = _params(seq_request)
    review = _review(client, insider_token, params, libraries[:1], LB.FAILED, "Low yield")
    assert f"{PREFIX}/cancel-status" in review

    status = get(client, f"{PREFIX}/cancel-status", insider_token, params=params)
    assert status.status_code == 200
    assert "Low yield" in status.text
    assert re.search(rf'value="{LB.FAILED.id}"\s+selected', status.text)
    assert f"{PREFIX}/select-libraries" in status.text

    selection = get(client, f"{PREFIX}/select-libraries", insider_token, params=params)
    assert selection.status_code == 200
    assert f'value="[{libraries[0].id}]"' in selection.text

    # Going forward again uses the new choices
    _review(client, insider_token, params, libraries[1:], LB.REJECTED)
    _confirm(client, insider_token, params)
    session.expire_all()
    assert [library.status for library in libraries] == [LB.POOLED, LB.REJECTED]


def test_changes_after_the_review_need_another_look(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str):
    seq_request, _, [pooled, other] = _request(session, user, LB.POOLED, LB.POOLED)
    params = _params(seq_request)
    _review(client, insider_token, params, [pooled], LB.FAILED)
    other.status = LB.SHARED  # the request would now be finished, which the review did not show
    session.commit()

    assert_form_invalid(_confirm(client, insider_token, params), "Statuses changed since this review was opened")
    session.expire_all()
    assert (pooled.status, seq_request.status) == (LB.POOLED, RQ.PREPARED)

    assert_htmx_redirect(_confirm(client, insider_token, params), f"/seq_requests/{seq_request.id}")
    session.expire_all()
    assert (pooled.status, seq_request.status) == (LB.FAILED, RQ.FINISHED)


def test_library_sequenced_after_the_review_is_locked(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str):
    seq_request, _, [pooled] = _request(session, user, LB.POOLED)
    params = _params(seq_request)
    _review(client, insider_token, params, [pooled], LB.FAILED)
    pooled.status = LB.SEQUENCED
    session.commit()
    assert_form_invalid(_confirm(client, insider_token, params), "Only admins can edit sequenced libraries")
    session.expire_all()
    assert pooled.status == LB.SEQUENCED


def test_entry_points(client: OpenGSyncTestClient, session: SyncSession, user, user_token: str, insider_token: str):
    seq_request, _, _ = _request(session, user, LB.POOLED)
    begin = f"{PREFIX}/begin?seq_request_id={seq_request.id}"
    assert begin in get(client, f"/seq_requests/{seq_request.id}", insider_token).text
    assert begin not in get(client, f"/seq_requests/{seq_request.id}", user_token).text
