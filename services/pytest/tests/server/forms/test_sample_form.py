"""SampleForm: edit rendering, name rules, status handling, and access control.

The form is edit-only — samples are created by the library-annotation and
sequencing-request flows, not here.
"""

import re

import pytest
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, queries as Q, categories as C

from ...db.create_units import create_group, create_project, create_sample, organism
from .._http import (
    assert_flash,
    assert_form_invalid,
    assert_htmx_redirect,
    get,
    post_form,
    post_form_csrf_mismatch,
)

EDIT = "/htmx/samples/{sample_id}/edit"
CSRF_FLASH = "Your form could not be submitted because the security token was invalid or missing"
DUPLICATE_MSG = "Project already has a sample with this name."


def _edit_path(sample_id: int) -> str:
    return EDIT.format(sample_id=sample_id)


# The organism of samples from ``create_sample`` (Human); the form posts it prefilled
_organism_id: int | None = None


@pytest.fixture(autouse=True)
def _sample_organism(session: SyncSession) -> None:
    global _organism_id
    _organism_id = organism(session).id


def _payload(name: str, status: int | None = None, organism_id: int | None = None) -> dict[str, str]:
    """``status`` defaults to unchanged for samples from ``create_sample`` (no status), the organism to theirs."""
    data: dict[str, str] = {"name": name, "organism": str(organism_id or _organism_id)}
    if status is not None:
        data["status"] = str(status)
    return data


def _affiliate(session: SyncSession, user: models.User, group: models.Group) -> None:
    session.save(
        Q.affiliation.create(user=user, group=group, type=C.AffiliationType.MEMBER),
        flush=True,
    )
    session.commit()


def _reload(session: SyncSession, sample: models.Sample) -> models.Sample:
    session.expire_all()
    return session.get_one(Q.sample.select(id=sample.id))


def test_sample_form_exposes_only_edit_routes():
    from server.forms.models.SampleForm import SampleForm

    assert {(route.method, route.name) for route in SampleForm._routes} == {
        ("GET", "SampleForm.Edit"),
        ("POST", "SampleForm.Edit"),
    }


def test_edit_form_get_renders_sample(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = get(client, _edit_path(sample.id), user_token)

    assert response.status_code == 200
    assert sample.name in response.text
    assert 'name="name"' in response.text
    assert 'name="status"' in response.text
    assert 'name="csrf_token"' in response.text


def test_edit_form_get_unknown_sample_is_404(client: TestClient, user_token: str):
    assert get(client, _edit_path(999999), user_token).status_code == 404


def test_edit_form_get_denied_for_stranger(
    client: TestClient,
    session: SyncSession,
    user,
    user_2_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    assert get(client, _edit_path(sample.id), user_2_token).status_code == 403


def test_edit_insider_persists_name_and_status(
    client: TestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Renamed_Sample", C.SampleStatus.STORED.id),
        token=insider_token,
    )

    assert_htmx_redirect(response, f"/samples/{sample.id}")
    assert_flash(response, "Changes saved!", category="success")

    updated = _reload(session, sample)
    assert updated.name == "Renamed_Sample"
    assert updated.status == C.SampleStatus.STORED


def test_edit_insider_can_clear_status(
    client: TestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    sample.status = C.SampleStatus.STORED
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Statusless_Sample", status=None),
        token=insider_token,
    )

    assert_htmx_redirect(response, f"/samples/{sample.id}")
    assert _reload(session, sample).status is None


def test_edit_denied_for_stranger(
    client: TestClient,
    session: SyncSession,
    user,
    user_2_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Stolen_Sample"),
        token=user_2_token,
    )

    assert response.status_code == 403
    assert _reload(session, sample).name == sample.name


def test_edit_insider_can_rename(
    client: TestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Insider_Renamed"),
        token=insider_token,
    )

    assert_htmx_redirect(response, f"/samples/{sample.id}")
    assert _reload(session, sample).name == "Insider_Renamed"


def test_edit_allowed_for_group_member(
    client: TestClient,
    session: SyncSession,
    user,
    user_2,
    user_2_token: str,
):
    project = create_project(session, user)
    group = create_group(session)
    project.group_id = group.id
    _affiliate(session, user_2, group)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Group_Renamed"),
        token=user_2_token,
    )

    assert_htmx_redirect(response, f"/samples/{sample.id}")
    assert _reload(session, sample).name == "Group_Renamed"


def test_edit_denied_on_non_draft_project(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    """Editing needs WRITE, which owners only have while the project is a draft.

    Legacy required only READ; tightened in the 2026-10 security review.
    """
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    original = sample.name
    project.status = C.ProjectStatus.PROCESSING
    session.commit()

    assert get(client, _edit_path(sample.id), user_token).status_code == 403
    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Not_Editable"),
        token=user_token,
    )

    assert response.status_code == 403
    assert _reload(session, sample).name == original



def test_edit_rejected_sample_denied_for_client(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    """Only insiders can edit a REJECTED sample (incl. un-rejecting it), even in a draft project."""
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    sample.status = C.SampleStatus.REJECTED
    original = sample.name
    session.commit()

    assert get(client, _edit_path(sample.id), user_token).status_code == 403
    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Not_Editable", C.SampleStatus.REJECTED.id),
        token=user_token,
    )

    assert response.status_code == 403
    assert _reload(session, sample).name == original


def test_edit_rejected_sample_allowed_for_insider(
    client: TestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    sample.status = C.SampleStatus.REJECTED
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Unrejected_Sample", C.SampleStatus.STORED.id),
        token=insider_token,
    )

    assert_htmx_redirect(response, f"/samples/{sample.id}")
    updated = _reload(session, sample)
    assert updated.name == "Unrejected_Sample"
    assert updated.status == C.SampleStatus.STORED

def test_edit_duplicate_name_within_project_rerenders(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    project = create_project(session, user)
    first = create_sample(session, user, project)
    second = create_sample(session, user, project)
    first.name = "Sample_One"
    second.name = "Sample_Two"
    session.commit()

    response = post_form(
        client,
        _edit_path(first.id),
        _payload("Sample_Two"),
        token=user_token,
    )

    assert_form_invalid(response, DUPLICATE_MSG)
    assert _reload(session, first).name == "Sample_One"


def test_edit_keeping_own_name_is_allowed(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    sample.name = "Keep_My_Name"
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload(sample.name),
        token=user_token,
    )

    assert_htmx_redirect(response, f"/samples/{sample.id}")
    assert _reload(session, sample).name == "Keep_My_Name"


def test_edit_same_name_in_another_project_is_allowed(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    other_project = create_project(session, user)
    taken = create_sample(session, user, other_project)
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    taken.name = "Shared_Name"
    sample.name = "Sample_Here"
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload(taken.name),
        token=user_token,
    )

    assert_htmx_redirect(response, f"/samples/{sample.id}")
    assert _reload(session, sample).name == "Shared_Name"


def test_edit_invalid_characters_rerenders(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Invalid Sample!"),
        token=user_token,
    )

    assert_form_invalid(response, "Invalid character in name")
    assert _reload(session, sample).name == sample.name


def test_edit_requires_name(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form(client, _edit_path(sample.id), {}, token=user_token)

    assert_form_invalid(response)
    assert "Sample Name is required" in response.text
    assert _reload(session, sample).name == sample.name


def test_edit_name_min_length(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("ab"),
        token=user_token,
    )

    assert_form_invalid(response)
    assert "at least 3" in response.text
    assert _reload(session, sample).name == sample.name


def test_edit_name_max_length(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("x" * (models.Sample.name.type.length + 1)),
        token=user_token,
    )

    assert_form_invalid(response)
    assert "at most 64" in response.text
    assert _reload(session, sample).name == sample.name


def test_edit_csrf_mismatch_rerenders(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form_csrf_mismatch(
        client,
        _edit_path(sample.id),
        _payload("CSRF Sample"),
        token=user_token,
    )

    assert_form_invalid(response)
    assert_flash(response, CSRF_FLASH, category="error")
    assert _reload(session, sample).name == sample.name

def test_edit_client_cannot_change_status(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Renamed_Sample", C.SampleStatus.STORED.id),
        token=user_token,
    )

    assert_form_invalid(response, "Only insiders can change sample status.")
    reloaded = _reload(session, sample)
    assert reloaded.status is None
    assert reloaded.name == sample.name


def test_edit_status_is_read_only_for_client(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
    insider_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    client_view = get(client, _edit_path(sample.id), user_token)
    insider_view = get(client, _edit_path(sample.id), insider_token)

    assert re.search(r'<select[^>]*\bdisabled\b[^>]*name="status"', client_view.text)
    assert not re.search(r'<select[^>]*\bdisabled\b[^>]*name="status"', insider_view.text)


def _selected_option(html: str, name: str) -> str | None:
    """Value of the ``selected`` <option> of the <select name=...>."""
    select = re.search(rf'<select[^>]*name="{name}"[^>]*>(.*?)</select>', html, re.S)
    assert select, f"select {name!r} not rendered"
    option = re.search(r'<option value="([^"]*)"[^>]*\bselected\b', select.group(1))
    return option.group(1) if option else None


def test_edit_persists_every_field(
    client: TestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    """Every editable field (name, status, organism) posted by an insider lands in the DB."""
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    sample.status = C.SampleStatus.WAITING_DELIVERY
    session.commit()

    new_status = C.SampleStatus.STORED
    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Every_Field_Edited", new_status.id, organism_id=organism(session, "Mouse").id),
        token=insider_token,
    )

    assert_htmx_redirect(response, f"/samples/{sample.id}")
    session.expire_all()
    session.refresh(sample)
    assert sample.name == "Every_Field_Edited"
    assert sample.status == new_status
    assert sample.organism.name == "Mouse"
    # untouched relations are not wiped
    assert sample.project_id == project.id
    assert sample.owner_id == user.id


def test_edit_form_prefills_name_and_status(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
    insider_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    sample.name = "Prefilled_Sample"
    sample.status = C.SampleStatus.STORED
    session.commit()

    for token in (insider_token, user_token):
        html = get(client, _edit_path(sample.id), token).text
        assert re.search(r'<input[^>]*value="Prefilled_Sample"[^>]*name="name"', html)
        assert _selected_option(html, "status") == str(C.SampleStatus.STORED.id)

    # read-only select for the client still carries the current status in a hidden input
    client_html = get(client, _edit_path(sample.id), user_token).text
    assert f'<input type="hidden" name="status" value="{C.SampleStatus.STORED.id}">' in client_html


def test_edit_form_prefills_empty_status(
    client: TestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    session.commit()

    html = get(client, _edit_path(sample.id), insider_token).text
    assert _selected_option(html, "status") == ""


def test_edit_client_rename_keeps_existing_status(
    client: TestClient,
    session: SyncSession,
    user,
    user_token: str,
):
    """A client resubmitting the prefilled (unchanged) status can rename without wiping it."""
    project = create_project(session, user)
    sample = create_sample(session, user, project)
    sample.status = C.SampleStatus.STORED
    session.commit()

    response = post_form(
        client,
        _edit_path(sample.id),
        _payload("Client_Renamed", C.SampleStatus.STORED.id),
        token=user_token,
    )

    assert_htmx_redirect(response, f"/samples/{sample.id}")
    session.expire_all()
    session.refresh(sample)
    assert sample.name == "Client_Renamed"
    assert sample.status == C.SampleStatus.STORED


# ── Sequenced libraries lock name and organism (admin only); a rename renames the sample's libraries ──


def _sample_with_library(session: SyncSession, user: models.User, status: C.LibraryStatus = C.LibraryStatus.DRAFT):
    from opengsync_db import actions
    from ...db.create_units import create_library, create_seq_request

    sample = create_sample(session, user, create_project(session, user))
    sample.name = "Locked_Sample"
    library = create_library(session, user, create_seq_request(session, user))
    library.sample_name = "Locked_Sample"
    library.status = status
    actions.link_sample_library(session, sample.id, library.id)
    session.commit()
    return sample, library


def test_edit_sequenced_sample_is_admin_only(client: TestClient, session: SyncSession, user, insider_token, admin_token):
    sample, library = _sample_with_library(session, user, C.LibraryStatus.SEQUENCED)

    rendered = get(client, _edit_path(sample.id), insider_token)
    assert rendered.status_code == 200
    assert "only admins can change its name or organism" in rendered.text

    response = post_form(client, _edit_path(sample.id), _payload("Renamed_Sample"), token=insider_token)
    assert_form_invalid(response, "only admins can change its name or organism")
    assert _reload(session, sample).name == "Locked_Sample"

    response = post_form(client, _edit_path(sample.id), _payload("Renamed_Sample"), token=admin_token)
    assert_htmx_redirect(response, f"/samples/{sample.id}")
    assert _reload(session, sample).name == "Renamed_Sample"
    session.expire_all()
    renamed = session.get_one(Q.library.select(id=library.id))
    assert renamed.sample_name == "Renamed_Sample"
    assert renamed.name == f"Renamed_Sample_{renamed.type.identifier}"


def test_edit_sequenced_sample_insider_can_still_change_status(client: TestClient, session: SyncSession, user, insider_token):
    sample, _ = _sample_with_library(session, user, C.LibraryStatus.SHARED)

    response = post_form(client, _edit_path(sample.id), _payload("Locked_Sample", status=C.SampleStatus.STORED.id), token=insider_token)
    assert_htmx_redirect(response, f"/samples/{sample.id}")
    assert _reload(session, sample).status == C.SampleStatus.STORED


def test_edit_customer_rename_renames_libraries(client: TestClient, session: SyncSession, user, user_token):
    sample, library = _sample_with_library(session, user)

    response = post_form(client, _edit_path(sample.id), _payload("Renamed_Sample"), token=user_token)
    assert_htmx_redirect(response, f"/samples/{sample.id}")
    session.expire_all()
    assert session.get_one(Q.library.select(id=library.id)).sample_name == "Renamed_Sample"
