"""SampleEditWorkflow: batch edit of sample name, organism and project.

Customers edit samples of their draft projects; insiders every sample, except that samples with a
sequenced library are admin-only. A rename also renames the libraries named after the sample.
"""

import json
import uuid

from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, queries as Q, categories as C, actions

from ...db.create_units import create_library, create_project, create_sample, create_seq_request, organism
from .._http import assert_flash, assert_form_invalid, assert_htmx_redirect, get, post_form, spreadsheet_payload


PREFIX = "/htmx/workflows/sample-edit"
COLUMNS = ["Sample ID", "Name", "Project", "Organism"]


class Setup:
    """A draft project of ``user`` with two samples in a draft request; ``library_a`` is named after sample a,
    ``mux_library`` (also of sample a) after its pool."""

    def __init__(self, session: SyncSession, user: models.User):
        self.session = session
        self.project = create_project(session, user)
        self.seq_request = create_seq_request(session, user)
        self.a = create_sample(session, user, self.project)
        self.a.name = "Sample_A"
        self.b = create_sample(session, user, self.project)
        self.b.name = "Sample_B"
        self.library_a = create_library(session, user, self.seq_request)
        self.library_a.sample_name = "Sample_A"
        self.mux_library = create_library(session, user, self.seq_request)
        self.mux_library.sample_name = "Pool_1"
        self.library_b = create_library(session, user, self.seq_request)
        self.library_b.sample_name = "Sample_B"
        actions.link_sample_library(session, self.a.id, self.library_a.id)
        actions.link_sample_library(session, self.a.id, self.mux_library.id)
        actions.link_sample_library(session, self.b.id, self.library_b.id)
        session.commit()

    def row(self, sample: models.Sample, name: str | None = None, project_id: int | None = None, organism_value=None) -> list:
        return [
            sample.id, name or sample.name, project_id or sample.project_id,
            organism_value if organism_value is not None else sample.organism_id,
        ]

    def reload(self, obj):
        self.session.expire_all()
        return self.session.get(type(obj), obj.id)


def _begin_and_select(client: TestClient, token: str, sample_ids: list[int], **context) -> tuple[dict, object]:
    params = {"uuid": str(uuid.uuid4()), **context}
    begun = get(client, f"{PREFIX}/begin", token, params=params)
    assert begun.status_code == 200, begun.text
    selected = post_form(
        client, f"{PREFIX}/select-samples", {"selected_sample_ids": json.dumps(sample_ids)}, token=token, params=params,
    )
    return params, selected


def _select_ok(client: TestClient, token: str, sample_ids: list[int], **context) -> dict:
    params, selected = _begin_and_select(client, token, sample_ids, **context)
    assert selected.status_code == 200, selected.text
    assert "Edit Samples" in selected.text
    return params


def _submit(client: TestClient, token: str, params: dict, *rows: list):
    return post_form(client, f"{PREFIX}/sample-edit-table", spreadsheet_payload(COLUMNS, list(rows)), token=token, params=params)


# ── Access ───────────────────────────────────────────────────────────


def test_begin_access(client: TestClient, session: SyncSession, user, user_token, user_2_token, insider_token):
    setup = Setup(session, user)

    assert get(client, f"{PREFIX}/begin", user_token).status_code == 403
    assert get(client, f"{PREFIX}/begin", insider_token).status_code == 200
    assert get(client, f"{PREFIX}/begin", user_token, params={"project_id": setup.project.id}).status_code == 200
    assert get(client, f"{PREFIX}/begin", user_token, params={"seq_request_id": setup.seq_request.id}).status_code == 200
    assert get(client, f"{PREFIX}/begin", user_2_token, params={"project_id": setup.project.id}).status_code == 403
    assert get(client, f"{PREFIX}/begin", user_2_token, params={"seq_request_id": setup.seq_request.id}).status_code == 403
    assert get(client, f"{PREFIX}/begin", insider_token, params={"project_id": 999999}).status_code == 404
    assert get(client, f"{PREFIX}/begin", insider_token, params={"seq_request_id": 999999}).status_code == 404


def test_table_step_needs_selection(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    response = _submit(client, user_token, {"uuid": str(uuid.uuid4()), "project_id": setup.project.id}, setup.row(setup.a))
    assert response.status_code == 400


def test_customer_cannot_edit_samples_of_non_draft_project(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    processing = create_project(session, user)
    processing.status = C.ProjectStatus.PROCESSING
    c = create_sample(session, user, processing)
    library_c = create_library(session, user, setup.seq_request)
    actions.link_sample_library(session, c.id, library_c.id)
    session.commit()

    assert get(client, f"{PREFIX}/begin", user_token, params={"project_id": processing.id}).status_code == 403

    # In a request with samples of a draft and of a processing project only the draft ones can be selected
    _, selected = _begin_and_select(client, user_token, [setup.a.id, c.id], seq_request_id=setup.seq_request.id)
    assert_form_invalid(selected, "You can only edit samples of your draft projects")


def test_begin_refused_without_editable_samples_in_request(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    setup.project.status = C.ProjectStatus.PROCESSING
    session.commit()
    assert get(client, f"{PREFIX}/begin", user_token, params={"seq_request_id": setup.seq_request.id}).status_code == 403


def test_selection_must_belong_to_context(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    other = create_sample(session, user, create_project(session, user))
    session.commit()

    _, selected = _begin_and_select(client, user_token, [setup.a.id, other.id], project_id=setup.project.id)
    assert_form_invalid(selected, "do not belong to this project/request")


def test_stranger_cannot_select_samples_through_own_context(client: TestClient, session: SyncSession, user, user_2, user_2_token):
    setup = Setup(session, user)
    own_project = create_project(session, user_2)
    session.commit()

    _, selected = _begin_and_select(client, user_2_token, [setup.a.id], project_id=own_project.id)
    assert_form_invalid(selected, "do not belong to this project/request")
    assert setup.reload(setup.a).name == "Sample_A"


# ── Editing ──────────────────────────────────────────────────────────


def test_customer_renames_and_changes_organism_libraries_follow(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    mouse = organism(session, "Mouse")
    session.commit()
    params = _select_ok(client, user_token, [setup.a.id, setup.b.id], project_id=setup.project.id)

    response = _submit(
        client, user_token, params,
        setup.row(setup.a, name="Sample_A2", organism_value=mouse.id),
        setup.row(setup.b),
    )
    assert_htmx_redirect(response, f"/projects/{setup.project.id}")
    assert_flash(response, "Changes saved (1 sample changed)!", "success")

    a = setup.reload(setup.a)
    assert a.name == "Sample_A2"
    assert a.organism_id == mouse.id
    library_a = setup.reload(setup.library_a)
    assert library_a.sample_name == "Sample_A2"
    assert library_a.name == f"Sample_A2_{library_a.type.identifier}"
    assert setup.reload(setup.mux_library).sample_name == "Pool_1"
    assert setup.reload(setup.library_b).sample_name == "Sample_B"


def test_seq_request_context_redirects_to_request(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    params = _select_ok(client, user_token, [setup.b.id], seq_request_id=setup.seq_request.id)
    response = _submit(client, user_token, params, setup.row(setup.b, name="Sample_B2"))
    assert_htmx_redirect(response, f"/seq_requests/{setup.seq_request.id}")
    assert setup.reload(setup.b).name == "Sample_B2"


def test_new_organism_is_created_unverified(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    params = _select_ok(client, user_token, [setup.a.id], project_id=setup.project.id)

    response = _submit(client, user_token, params, setup.row(setup.a, organism_value="Axolotl"))
    assert_htmx_redirect(response, f"/projects/{setup.project.id}")
    a = setup.reload(setup.a)
    assert a.organism.name == "Axolotl"
    assert not a.organism.verified


def test_not_an_organism_is_refused(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    params = _select_ok(client, user_token, [setup.a.id], project_id=setup.project.id)
    assert_form_invalid(_submit(client, user_token, params, setup.row(setup.a, organism_value="unknown")), "is not an organism")


def test_swapping_names_within_batch(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    params = _select_ok(client, user_token, [setup.a.id, setup.b.id], project_id=setup.project.id)

    response = _submit(
        client, user_token, params,
        setup.row(setup.a, name="Sample_B"),
        setup.row(setup.b, name="Sample_A"),
    )
    assert_htmx_redirect(response, f"/projects/{setup.project.id}")
    assert setup.reload(setup.a).name == "Sample_B"
    assert setup.reload(setup.b).name == "Sample_A"
    assert setup.reload(setup.library_a).sample_name == "Sample_B"
    assert setup.reload(setup.library_b).sample_name == "Sample_A"


def test_name_clashes_are_refused(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    c = create_sample(session, user, setup.project)
    c.name = "Sample_C"
    session.commit()
    params = _select_ok(client, user_token, [setup.a.id, setup.b.id], project_id=setup.project.id)

    response = _submit(client, user_token, params, setup.row(setup.a, name="Sample_C"), setup.row(setup.b))
    assert_form_invalid(response, "The project already has a sample named 'Sample_C'")

    response = _submit(client, user_token, params, setup.row(setup.a, name="Same"), setup.row(setup.b, name="Same"))
    assert_form_invalid(response, "'Same' is used twice for the same project")
    assert setup.reload(setup.a).name == "Sample_A"


def test_customer_moves_sample_into_own_draft_project(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    target = create_project(session, user)
    session.commit()
    params = _select_ok(client, user_token, [setup.a.id], project_id=setup.project.id)

    response = _submit(client, user_token, params, setup.row(setup.a, project_id=target.id))
    assert_htmx_redirect(response, f"/projects/{setup.project.id}")
    assert setup.reload(setup.a).project_id == target.id


def test_move_into_project_with_same_name_is_refused(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    target = create_project(session, user)
    clash = create_sample(session, user, target)
    clash.name = "Sample_A"
    session.commit()
    params = _select_ok(client, user_token, [setup.a.id], project_id=setup.project.id)

    response = _submit(client, user_token, params, setup.row(setup.a, project_id=target.id))
    assert_form_invalid(response, "The project already has a sample named 'Sample_A'")
    assert setup.reload(setup.a).project_id == setup.project.id


def test_customer_cannot_move_into_foreign_or_submitted_project(
    client: TestClient, session: SyncSession, user, user_2, user_token,
):
    setup = Setup(session, user)
    foreign = create_project(session, user_2)
    submitted = create_project(session, user)
    submitted.status = C.ProjectStatus.PROCESSING
    session.commit()
    params = _select_ok(client, user_token, [setup.a.id], project_id=setup.project.id)

    for target in (foreign, submitted):
        response = _submit(client, user_token, params, setup.row(setup.a, project_id=target.id))
        assert response.status_code == 202
        assert setup.reload(setup.a).project_id == setup.project.id


def test_insider_moves_sample_into_any_project(client: TestClient, session: SyncSession, user, user_2, insider_token):
    setup = Setup(session, user)
    target = create_project(session, user_2)
    target.status = C.ProjectStatus.PROCESSING
    setup.project.status = C.ProjectStatus.PROCESSING
    session.commit()
    params = _select_ok(client, insider_token, [setup.a.id])

    response = _submit(client, insider_token, params, setup.row(setup.a, project_id=target.id))
    assert_htmx_redirect(response, "/")
    assert setup.reload(setup.a).project_id == target.id


def test_customer_rename_refused_when_library_already_submitted(client: TestClient, session: SyncSession, user, user_token):
    setup = Setup(session, user)
    setup.seq_request.status = C.SeqRequestStatus.SUBMITTED
    session.commit()
    params = _select_ok(client, user_token, [setup.a.id], project_id=setup.project.id)

    response = _submit(client, user_token, params, setup.row(setup.a, name="Sample_A2"))
    assert_form_invalid(response, "Renaming changes the name of libraries you can no longer edit")
    assert setup.reload(setup.a).name == "Sample_A"


# ── Sequenced libraries: admin only ──────────────────────────────────


def test_sequenced_sample_is_admin_only(client: TestClient, session: SyncSession, user, insider_token, admin_token):
    setup = Setup(session, user)
    setup.library_a.status = C.LibraryStatus.SEQUENCED
    session.commit()

    _, selected = _begin_and_select(client, insider_token, [setup.a.id])
    assert_form_invalid(selected, "Only admins can edit samples with sequenced libraries")

    params = _select_ok(client, admin_token, [setup.a.id])
    response = _submit(client, admin_token, params, setup.row(setup.a, name="Sample_A2"))
    assert_htmx_redirect(response, "/")
    assert setup.reload(setup.a).name == "Sample_A2"
    assert setup.reload(setup.library_a).sample_name == "Sample_A2"


def test_failed_or_qc_libraries_do_not_lock(client: TestClient, session: SyncSession, user, insider_token):
    setup = Setup(session, user)
    setup.library_a.status = C.LibraryStatus.FAILED
    setup.mux_library.status = C.LibraryStatus.QC_COMPLETED
    session.commit()

    params = _select_ok(client, insider_token, [setup.a.id])
    response = _submit(client, insider_token, params, setup.row(setup.a, name="Sample_A2"))
    assert_htmx_redirect(response, "/")


def test_sample_sequenced_after_selection_is_refused(client: TestClient, session: SyncSession, user, insider_token):
    setup = Setup(session, user)
    params = _select_ok(client, insider_token, [setup.a.id])
    setup.library_a.status = C.LibraryStatus.SHARED
    session.commit()

    response = _submit(client, insider_token, params, setup.row(setup.a, name="Sample_A2"))
    assert_form_invalid(response, "Only admins can edit samples with sequenced libraries")


def test_selection_table_lists_only_editable_samples(client: TestClient, session: SyncSession, user, insider_token, admin_token):
    setup = Setup(session, user)
    setup.library_a.status = C.LibraryStatus.ARCHIVED
    session.commit()

    params = {"project_id": setup.project.id, "browse": "sample-edit", "editable": True}
    insider_table = get(client, "/htmx/samples/render-table-page", insider_token, params=params)
    assert insider_table.status_code == 200
    assert "Sample_B" in insider_table.text and "Sample_A" not in insider_table.text

    admin_table = get(client, "/htmx/samples/render-table-page", admin_token, params=params)
    assert "Sample_A" in admin_table.text and "Sample_B" in admin_table.text
    # A cell per column: id, name, project, organism, status
    row = admin_table.text[admin_table.text.index(f'id="sample-row-{setup.b.id}"'):]
    row = row[:row.index("</tr>")]
    assert row.count("<td") == 4
    assert (setup.project.identifier or setup.project.title) in row
    assert setup.b.organism.name in row


def test_query_editable_projects(client: TestClient, session: SyncSession, user, user_2, user_token, insider_token):
    own = create_project(session, user)
    submitted = create_project(session, user)
    submitted.status = C.ProjectStatus.PROCESSING
    foreign = create_project(session, user_2)
    session.commit()

    customer = get(client, "/htmx/projects/query-editable", user_token)
    assert customer.status_code == 200
    assert own.title in customer.text
    assert submitted.title not in customer.text and foreign.title not in customer.text

    insider = get(client, "/htmx/projects/query-editable", insider_token, params={"word": foreign.title})
    assert foreign.title in insider.text


# ── Entry points ─────────────────────────────────────────────────────


def test_project_page_entry(client: TestClient, session: SyncSession, user, user_token):
    draft = create_project(session, user)
    processing = create_project(session, user)
    processing.status = C.ProjectStatus.PROCESSING
    session.commit()
    disabled = "Samples can only be edited while the project is a draft."

    page = get(client, f"/projects/{draft.id}", user_token)
    assert page.status_code == 200
    assert f"/htmx/workflows/sample-edit/begin?project_id={draft.id}" in page.text
    assert disabled not in page.text

    page = get(client, f"/projects/{processing.id}", user_token)
    assert disabled in page.text


def test_seq_request_page_tile(client: TestClient, session: SyncSession, user, user_token, insider_token):
    setup = Setup(session, user)
    begin = f"/htmx/workflows/sample-edit/begin?seq_request_id={setup.seq_request.id}"

    page = get(client, f"/seq_requests/{setup.seq_request.id}", user_token)
    assert page.status_code == 200
    assert begin in page.text
    assert "Samples can only be edited while their project is a draft." not in page.text

    setup.project.status = C.ProjectStatus.PROCESSING
    session.commit()
    page = get(client, f"/seq_requests/{setup.seq_request.id}", user_token)
    assert "Samples can only be edited while their project is a draft." in page.text

    # Insiders: only sequenced libraries lock samples
    page = get(client, f"/seq_requests/{setup.seq_request.id}", insider_token)
    assert "Samples with sequenced libraries can only be edited by admins." not in page.text
    for library in (setup.library_a, setup.library_b):
        library.status = C.LibraryStatus.SEQUENCED
    session.commit()
    page = get(client, f"/seq_requests/{setup.seq_request.id}", insider_token)
    assert "Samples with sequenced libraries can only be edited by admins." in page.text


def test_insider_dashboard_tile(client: TestClient, insider_token):
    page = get(client, "/", insider_token)
    assert page.status_code == 200
    assert "/htmx/workflows/sample-edit/begin" in page.text
