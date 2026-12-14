"""Seq request page: placement of the insider 'Review' tab across request statuses."""

import re
from decimal import Decimal

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, actions, models, categories as C

from ..db.create_units import create_seq_request, create_library, create_project, create_sample, create_contact, create_protocol, create_file
from ._http import get, post_form, flush_redis, assert_htmx_redirect

REVIEW_TAB = 'data-bs-target="#request-review-tab"'
DATA_TAB = 'data-bs-target="#request-data_paths-tab"'
CHECKLIST_TAB = 'data-bs-target="#request-checklist-tab"'
SHARE_TAB = 'data-bs-target="#request-share-tab"'
PROCESS_BUTTON = "Process Request"


def _page(client: TestClient, session: SyncSession, user, token: str, status: C.SeqRequestStatus) -> str:
    seq_request = create_seq_request(session, user)
    seq_request.status = status
    session.save(seq_request)
    session.commit()
    flush_redis(client)
    response = get(client, f"/seq_requests/{seq_request.id}", token)
    assert response.status_code == 200
    return response.text


def test_submitted_review_tab_first_and_active(client: TestClient, session: SyncSession, user, insider_token: str):
    html = _page(client, session, user, insider_token, C.SeqRequestStatus.SUBMITTED)
    assert html.index(REVIEW_TAB) < html.index(CHECKLIST_TAB)
    assert 'class="tab-pane fade show active" id="request-review-tab"' in html
    assert PROCESS_BUTTON in html


@pytest.mark.parametrize("status", [  # type: ignore[attr-defined]
    C.SeqRequestStatus.ACCEPTED,
    C.SeqRequestStatus.SAMPLES_RECEIVED,
    C.SeqRequestStatus.FINISHED,
    C.SeqRequestStatus.REJECTED,
])
def test_reviewed_request_keeps_review_tab_last(
    client: TestClient, session: SyncSession, user, insider_token: str, status: C.SeqRequestStatus,
):
    html = _page(client, session, user, insider_token, status)
    assert html.count(REVIEW_TAB) == 1
    assert html.index(REVIEW_TAB) > html.index(DATA_TAB)
    assert html.index(DATA_TAB) < html.index(SHARE_TAB) < html.index(REVIEW_TAB)
    assert 'class="tab-pane fade " id="request-review-tab"' in html
    assert 'class="tab-pane fade show active" id="request-checklist-tab"' in html
    assert PROCESS_BUTTON not in html


def test_draft_request_has_no_review_tab(client: TestClient, session: SyncSession, user, insider_token: str):
    html = _page(client, session, user, insider_token, C.SeqRequestStatus.DRAFT)
    assert REVIEW_TAB not in html


def test_share_tab_is_last_tab(client: TestClient, session: SyncSession, user, user_token: str):
    html = _page(client, session, user, user_token, C.SeqRequestStatus.DRAFT)
    tabs = html[:html.index('<div class="page-content">')]
    assert tabs.rindex('data-bs-target="#') == tabs.index(SHARE_TAB)


def test_client_never_sees_review_tab(client: TestClient, session: SyncSession, user, user_token: str):
    html = _page(client, session, user, user_token, C.SeqRequestStatus.ACCEPTED)
    assert REVIEW_TAB not in html


MANUAL_STEPS = [
    "technical_requirements", "check_contacts", "auth_form_checked", "check_comments",
    "check_submission_date", "check_overview", "samples_checked", "check_libraries", "check_share_emails",
]


def _review_count(html: str) -> str:
    button = html[html.index(REVIEW_TAB):]
    button = button[:button.index("</button>")]
    return button[button.index('<span class="tab-count'):]


def test_raw_samples_count_skips_not_relevant_steps(client: TestClient, session: SyncSession, user, insider_token: str):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES)
    seq_request.status = C.SeqRequestStatus.ACCEPTED
    seq_request.review_checklist = {step: True for step in MANUAL_STEPS}
    seq_request.authorized_cost_cap = Decimal("0")
    session.save(seq_request)
    _attach_auth_form(session, seq_request)
    flush_redis(client)

    html = get(client, f"/seq_requests/{seq_request.id}", insider_token).text

    assert _review_count(html) == '<span class="tab-count tab-count-done">10/10</span>'


def test_libraries_without_mux_skip_multiplexing_step(client: TestClient, session: SyncSession, user, insider_token: str):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.POOLED_LIBRARIES)
    seq_request.status = C.SeqRequestStatus.SUBMITTED
    create_library(session, user, seq_request)
    session.commit()
    flush_redis(client)

    html = get(client, f"/seq_requests/{seq_request.id}", insider_token).text

    assert _review_count(html).endswith("/13</span>")


def test_mux_libraries_keep_multiplexing_step(client: TestClient, session: SyncSession, user, insider_token: str):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.POOLED_LIBRARIES)
    seq_request.status = C.SeqRequestStatus.SUBMITTED
    create_library(session, user, seq_request).mux_type = C.MUXType.TENX_OLIGO
    session.commit()
    flush_redis(client)

    html = get(client, f"/seq_requests/{seq_request.id}", insider_token).text

    assert _review_count(html).endswith("/14</span>")


def test_review_shows_pi_contact_and_library_organisms(client: TestClient, session: SyncSession, user, insider_token: str):
    seq_request = create_seq_request(session, user)
    seq_request.status = C.SeqRequestStatus.SUBMITTED
    pi = create_contact(session)
    pi.email = "pi@example.org"
    seq_request.pi_contact_id = pi.id
    sample = create_sample(session, user, create_project(session, user), organism_name="Human")
    for _ in range(2):
        library = create_library(session, user, seq_request)
        actions.link_sample_library(session, sample.id, library.id)
    session.commit()
    flush_redis(client)

    html = get(client, f"/htmx/seq_requests/{seq_request.id}/review-checklist", insider_token, htmx=True).text

    assert "<h4>PI Contact</h4>" in html
    assert pi.name in html and "pi@example.org" in html
    assert ">Organism</th>" in html
    assert "Human" in html
    # One row per sample, however many libraries it has; insiders get a link to the organism
    assert html.count('title="Homo sapiens">Human</a>') == 1


def test_review_shows_empty_pi_contact_when_missing(client: TestClient, session: SyncSession, user, insider_token: str):
    seq_request = create_seq_request(session, user)
    session.commit()
    html = get(client, f"/htmx/seq_requests/{seq_request.id}/review-checklist", insider_token, htmx=True).text
    assert "Check Submission Contacts" in html
    assert "<h4>PI Contact</h4>" in html
    assert "<label>PI Name</label>" in html and "<label>PI Email</label>" in html


# ── Manual check history ─────────────────────────────────────────────────────

def _logs(session: SyncSession, seq_request_id: int) -> list[models.ChecklistLog]:
    session.expire_all()
    return list(session.execute(
        sa.select(models.ChecklistLog).where(models.ChecklistLog.seq_request_id == seq_request_id).order_by(models.ChecklistLog.id)
    ).scalars())


def _toggle(client: TestClient, seq_request_id: int, action: str, step: str, token: str):
    return post_form(client, f"/htmx/seq_requests/{seq_request_id}/{action}/{step}", {}, token=token, htmx=True)


def test_check_and_uncheck_are_logged(client: TestClient, session: SyncSession, insider, insider_token: str):
    seq_request = create_seq_request(session, insider)
    session.commit()

    assert_htmx_redirect(_toggle(client, seq_request.id, "review-check", "check_overview", insider_token), f"/seq_requests/{seq_request.id}")
    # Checking an already checked step changes nothing and is not logged again
    assert_htmx_redirect(_toggle(client, seq_request.id, "review-check", "check_overview", insider_token), f"/seq_requests/{seq_request.id}")
    assert_htmx_redirect(_toggle(client, seq_request.id, "review-uncheck", "check_overview", insider_token), f"/seq_requests/{seq_request.id}")

    logs = _logs(session, seq_request.id)
    assert [(log.step, log.checked) for log in logs] == [("check_overview", True), ("check_overview", False)]
    assert all(log.actor_id == insider.id for log in logs)
    assert all(log.checklist_type == C.ChecklistType.SEQ_REQUEST_REVIEW for log in logs)
    assert logs[0].timestamp_utc <= logs[1].timestamp_utc


@pytest.mark.parametrize("action", ["review-check", "review-uncheck"])  # type: ignore[attr-defined]
def test_unknown_review_step_rejected(client: TestClient, session: SyncSession, insider, insider_token: str, action: str):
    seq_request = create_seq_request(session, insider)
    session.commit()

    assert _toggle(client, seq_request.id, action, "not_a_step", insider_token).status_code == 400

    assert _logs(session, seq_request.id) == []
    assert "not_a_step" not in (session.get_one(sa.select(models.SeqRequest).where(models.SeqRequest.id == seq_request.id)).review_checklist or {})


def test_review_checklist_shows_history(client: TestClient, session: SyncSession, insider, insider_token: str):
    seq_request = create_seq_request(session, insider)
    session.commit()
    _toggle(client, seq_request.id, "review-check", "check_contacts", insider_token)

    response = get(client, f"/htmx/seq_requests/{seq_request.id}/review-checklist", insider_token, htmx=True)
    assert response.status_code == 200
    html = response.text
    assert 'data-bs-target="#request-review-check_contacts-history"' in html
    assert "bi-clock-history" in html
    assert f"checked by {insider.name}" in html
    # The overview opens as a popup on the same page
    assert 'data-bs-target="#request-overview"' in html
    assert "tab=request-overview" not in html


def test_checklist_log_deleted_with_request(client: TestClient, session: SyncSession, insider, insider_token: str):
    seq_request = create_seq_request(session, insider)
    session.commit()
    seq_request_id = seq_request.id
    _toggle(client, seq_request_id, "review-check", "check_comments", insider_token)
    assert len(_logs(session, seq_request_id)) == 1

    session.delete(session.get_one(sa.select(models.SeqRequest).where(models.SeqRequest.id == seq_request_id)))
    session.commit()

    assert _logs(session, seq_request_id) == []


# ── Share emails ─────────────────────────────────────────────────────────────

def _with_share_email(session: SyncSession, seq_request: models.SeqRequest, email: str = "share@example.com") -> None:
    seq_request.delivery_email_links.append(models.links.SeqRequestDeliveryEmailLink(email=email))
    session.save(seq_request)


def test_review_checklist_has_share_email_step(client: TestClient, session: SyncSession, user, insider_token: str):
    seq_request = create_seq_request(session, user)
    seq_request.status = C.SeqRequestStatus.SUBMITTED
    _with_share_email(session, seq_request)
    session.commit()

    html = get(client, f"/htmx/seq_requests/{seq_request.id}/review-checklist", insider_token, htmx=True).text

    assert "⚠️ Check Data Share Emails" in html
    assert f"/htmx/seq_requests/{seq_request.id}/share-email?context=review" in html
    assert f"/htmx/seq_requests/{seq_request.id}/review-check/check_share_emails" in html


def test_review_share_email_step_flags_missing_emails(client: TestClient, session: SyncSession, user, insider_token: str):
    seq_request = create_seq_request(session, user)
    seq_request.status = C.SeqRequestStatus.SUBMITTED
    session.commit()

    html = get(client, f"/htmx/seq_requests/{seq_request.id}/review-checklist", insider_token, htmx=True).text

    assert "❗ Check Data Share Emails" in html


def test_share_email_step_is_checked_manually(client: TestClient, session: SyncSession, user, insider, insider_token: str):
    seq_request = create_seq_request(session, user)
    seq_request.status = C.SeqRequestStatus.SUBMITTED
    _with_share_email(session, seq_request)
    session.commit()

    assert_htmx_redirect(_toggle(client, seq_request.id, "review-check", "check_share_emails", insider_token), f"/seq_requests/{seq_request.id}")

    html = get(client, f"/htmx/seq_requests/{seq_request.id}/review-checklist", insider_token, htmx=True).text
    assert "✅ Check Data Share Emails" in html
    assert f"/htmx/seq_requests/{seq_request.id}/review-uncheck/check_share_emails" in html
    assert [(log.step, log.checked, log.actor_id) for log in _logs(session, seq_request.id)] == [("check_share_emails", True, insider.id)]


@pytest.mark.parametrize("action", ["review-check", "review-uncheck"])  # type: ignore[attr-defined]
def test_owner_cannot_toggle_share_email_step(client: TestClient, session: SyncSession, user, user_token: str, action: str):
    seq_request = create_seq_request(session, user)
    seq_request.status = C.SeqRequestStatus.SUBMITTED
    session.commit()

    assert _toggle(client, seq_request.id, action, "check_share_emails", user_token).status_code == 403
    assert _logs(session, seq_request.id) == []


def _submit_step_icon(html: str) -> str:
    match = re.search(r'<span id="request-submit-share-emails-icon">(.*?)</span>', html)
    assert match is not None
    return match.group(1)


def test_submit_checklist_share_email_step(client: TestClient, session: SyncSession, user, user_token: str):
    seq_request = create_seq_request(session, user)
    session.commit()
    path = f"/htmx/seq_requests/{seq_request.id}/submit-checklist"

    html = get(client, path, user_token, htmx=True).text
    assert _submit_step_icon(html) == "⚠️"
    assert "Add Data Share Emails" in html
    assert f"/htmx/seq_requests/{seq_request.id}/share-email?context=submit" in html
    # the step comes right before the submit step
    assert html.index("Add Data Share Emails") < html.index("Submit Sequencing Request for Review")

    _with_share_email(session, seq_request)
    session.commit()
    assert _submit_step_icon(get(client, path, user_token, htmx=True).text) == "✅"


def _checklist_count(html: str) -> str:
    button = html[html.index(CHECKLIST_TAB):]
    button = button[:button.index("</button>")]
    return button[button.index('<span class="tab-count'):]


def test_share_email_counts_toward_submit_checklist(client: TestClient, session: SyncSession, user, user_token: str):
    seq_request = create_seq_request(session, user)
    session.commit()
    flush_redis(client)
    path = f"/seq_requests/{seq_request.id}"

    assert _checklist_count(get(client, path, user_token).text) == '<span class="tab-count tab-count-pending">0/5</span>'

    _with_share_email(session, seq_request)
    session.commit()
    assert _checklist_count(get(client, path, user_token).text) == '<span class="tab-count tab-count-pending">1/5</span>'


# ── Library protocols (pooled / un-pooled libraries) ─────────────────────────

def _review_checklist(session: SyncSession, seq_request_id: int) -> dict:
    session.expire_all()
    return session.get_one(sa.select(models.SeqRequest).where(models.SeqRequest.id == seq_request_id)).get_review_checklist()


@pytest.mark.parametrize("submission_type", [C.SubmissionType.RAW_SAMPLES, C.SubmissionType.QC_ONLY])  # type: ignore[attr-defined]
def test_protocol_step_not_relevant_without_libraries_submitted(
    client: TestClient, session: SyncSession, user, insider_token: str, submission_type: C.SubmissionType,
):
    seq_request = create_seq_request(session, user, submission_type=submission_type)
    create_library(session, user, seq_request)
    session.commit()

    assert _review_checklist(session, seq_request.id)["check_protocols"] is None
    html = get(client, f"/htmx/seq_requests/{seq_request.id}/review-checklist", insider_token, htmx=True).text
    assert "🚫 Check Library Protocols" in html


@pytest.mark.parametrize("submission_type", [C.SubmissionType.POOLED_LIBRARIES, C.SubmissionType.UNPOOLED_LIBRARIES])  # type: ignore[attr-defined]
def test_protocol_step_needs_a_read_structure_for_every_library(
    client: TestClient, session: SyncSession, user, insider_token: str, submission_type: C.SubmissionType,
):
    seq_request = create_seq_request(session, user, submission_type=submission_type)
    with_protocol, without_protocol = create_library(session, user, seq_request), create_library(session, user, seq_request)
    protocol = create_protocol(session)
    with_protocol.protocol_id = protocol.id
    session.commit()

    # Neither the protocol nor the other library has a read structure
    assert _review_checklist(session, seq_request.id)["check_protocols"] is False
    html = get(client, f"/htmx/seq_requests/{seq_request.id}/review-checklist", insider_token, htmx=True).text
    assert "⚠️ Check Library Protocols" in html
    assert client.app.url_path_for("LibraryProtocolReviewAction.Begin", seq_request_id=seq_request.id) in html  # type: ignore[attr-defined]

    protocol.read_structure = "28T,10B,10B,90T"
    session.save(protocol)
    session.commit()
    assert _review_checklist(session, seq_request.id)["check_protocols"] is False

    without_protocol = session.get_one(sa.select(models.Library).where(models.Library.id == without_protocol.id))
    without_protocol.read_structure = "50T,8B,8B,50T"
    session.save(without_protocol)
    session.commit()
    assert _review_checklist(session, seq_request.id)["check_protocols"] is True
    html = get(client, f"/htmx/seq_requests/{seq_request.id}/review-checklist", insider_token, htmx=True).text
    assert "✅ Check Library Protocols" in html


@pytest.mark.parametrize("action", ["review-check", "review-uncheck"])  # type: ignore[attr-defined]
def test_protocol_step_cannot_be_toggled(client: TestClient, session: SyncSession, insider, insider_token: str, action: str):
    seq_request = create_seq_request(session, insider)
    session.commit()

    response = _toggle(client, seq_request.id, action, "check_protocols", insider_token)

    assert response.status_code == 400
    assert _logs(session, seq_request.id) == []


# ── Library.read_structure ───────────────────────────────────────────────────

def test_library_read_structure_falls_back_to_the_protocol(session: SyncSession, user):
    seq_request = create_seq_request(session, user)
    library = create_library(session, user, seq_request)
    assert library.read_structure is None  # no protocol, no own read structure

    protocol = create_protocol(session)
    library.protocol_id = protocol.id
    session.save(library)
    session.commit()
    session.expire_all()
    assert session.get_one(sa.select(models.Library).where(models.Library.id == library.id)).read_structure is None

    protocol = session.get_one(sa.select(models.Protocol).where(models.Protocol.id == protocol.id))
    protocol.read_structure = "28T,10B,10B,90T"
    session.commit()
    session.expire_all()
    library = session.get_one(sa.select(models.Library).where(models.Library.id == library.id))
    assert library.read_structure == "28T,10B,10B,90T"
    assert library._read_structure is None

    library.read_structure = "50T,8B,8B,50T"
    session.commit()
    session.expire_all()
    library = session.get_one(sa.select(models.Library).where(models.Library.id == library.id))
    assert library.read_structure == "50T,8B,8B,50T"
    # Stored in the 'read_structure' column
    assert session.scalar(sa.text("SELECT read_structure FROM library WHERE id = :id"), {"id": library.id}) == "50T,8B,8B,50T"


def test_library_read_structure_expression(session: SyncSession, user):
    seq_request = create_seq_request(session, user)
    protocol = create_protocol(session)
    protocol.read_structure = "28T,10B,10B,90T"
    own, inherited, missing = (create_library(session, user, seq_request) for _ in range(3))
    own.read_structure = "50T,8B,8B,50T"
    own.protocol_id = protocol.id
    inherited.protocol_id = protocol.id
    session.commit()

    rows = dict(session.execute(
        sa.select(models.Library.id, models.Library.read_structure).where(models.Library.seq_request_id == seq_request.id)
    ).all())

    assert rows == {own.id: "50T,8B,8B,50T", inherited.id: "28T,10B,10B,90T", missing.id: None}
    assert session.scalars(
        sa.select(models.Library.id).where(models.Library.seq_request_id == seq_request.id, models.Library.read_structure.is_(None))
    ).all() == [missing.id]


# ── Check Sequencing Authorization Form: needs the form and its authorized cost ──


def _attach_auth_form(session: SyncSession, seq_request: models.SeqRequest) -> None:
    auth_form = create_file(session, seq_request=seq_request)
    auth_form.type = C.MediaFileType.SEQ_AUTH_FORM
    session.commit()


def _submitted(session: SyncSession, user, auth_form: bool = True) -> models.SeqRequest:
    seq_request = create_seq_request(session, user)
    seq_request.status = C.SeqRequestStatus.SUBMITTED
    session.save(seq_request)
    session.commit()
    if auth_form:
        _attach_auth_form(session, seq_request)
    return seq_request


def _check_auth_form(client: TestClient, token: str, seq_request_id: int, data: dict):
    return post_form(client, f"/htmx/seq_requests/{seq_request_id}/review-check/auth_form_checked", data, token=token, htmx=True)


def _stored(session: SyncSession, seq_request_id: int) -> models.SeqRequest:
    session.expire_all()
    return session.get_one(sa.select(models.SeqRequest).where(models.SeqRequest.id == seq_request_id))


@pytest.mark.parametrize("raw, expected", [("1234.5", Decimal("1234.50")), ("0", Decimal("0.00")), ("99,99", Decimal("99.99"))])  # type: ignore[attr-defined]
def test_check_auth_form_stores_cost(client: TestClient, session: SyncSession, user, insider_token: str, raw: str, expected: Decimal):
    seq_request = _submitted(session, user)

    assert_htmx_redirect(_check_auth_form(client, insider_token, seq_request.id, {"authorized_cost_cap": raw}), f"/seq_requests/{seq_request.id}")

    stored = _stored(session, seq_request.id)
    assert stored.authorized_cost_cap == expected
    assert stored.get_review_checklist()["auth_form_checked"] is True


@pytest.mark.parametrize("raw", ["", "-1", "abc", "nan", "1e12"])  # type: ignore[attr-defined]
def test_check_auth_form_rejects_missing_or_invalid_cost(client: TestClient, session: SyncSession, user, insider_token: str, raw: str):
    seq_request = _submitted(session, user)

    assert _check_auth_form(client, insider_token, seq_request.id, {"authorized_cost_cap": raw}).status_code == 400

    stored = _stored(session, seq_request.id)
    assert stored.authorized_cost_cap is None
    assert not stored.get_review_checklist()["auth_form_checked"]


def test_check_auth_form_requires_uploaded_form(client: TestClient, session: SyncSession, user, insider_token: str):
    seq_request = _submitted(session, user, auth_form=False)

    assert _check_auth_form(client, insider_token, seq_request.id, {"authorized_cost_cap": "100"}).status_code == 400

    stored = _stored(session, seq_request.id)
    assert stored.authorized_cost_cap is None
    assert not stored.get_review_checklist()["auth_form_checked"]


def test_auth_form_step_unchecked_without_cost_or_form(session: SyncSession, user):
    # Requests checked before the cost existed, or whose form was removed afterwards, show the step unchecked
    seq_request = _submitted(session, user)
    seq_request.review_checklist = {"auth_form_checked": True}
    session.save(seq_request)
    session.commit()
    assert _stored(session, seq_request.id).get_review_checklist()["auth_form_checked"] is False

    seq_request = _stored(session, seq_request.id)
    seq_request.authorized_cost_cap = Decimal("10")
    session.save(seq_request)
    session.commit()
    assert _stored(session, seq_request.id).get_review_checklist()["auth_form_checked"] is True

    session.delete(_stored(session, seq_request.id).seq_auth_form_file)
    session.commit()
    assert not _stored(session, seq_request.id).get_review_checklist()["auth_form_checked"]


def test_review_renders_cost_input_and_checked_cost(client: TestClient, session: SyncSession, user, insider_token: str):
    seq_request = _submitted(session, user)
    flush_redis(client)
    path = f"/htmx/seq_requests/{seq_request.id}/review-checklist"

    html = get(client, path, insider_token, htmx=True).text
    assert 'name="authorized_cost_cap"' in html

    assert_htmx_redirect(_check_auth_form(client, insider_token, seq_request.id, {"authorized_cost_cap": "1500"}))
    flush_redis(client)
    html = get(client, path, insider_token, htmx=True).text
    assert 'name="authorized_cost_cap"' not in html
    assert "Authorized Cost" in html and "1500.00" in html
