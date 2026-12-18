"""SampleLinksWorkflow: insiders edit which samples belong to libraries.

Select libraries → link table (Library + Sample; a deleted row unlinks, an added row links, a typed name is a new
sample) → new samples (project, organism) → their attributes → one multiplexing step per mux type → confirm.
Nothing is written before the confirmation.
"""

import json
import re
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, queries as Q, categories as C, actions

from ...db.create_units import create_lab_prep, create_library, create_project, create_sample, create_seq_request, organism
from .._http import assert_flash, assert_form_invalid, assert_htmx_redirect, get, post_form, spreadsheet_payload
from .library_annotation._workflow import spreadsheet_records

LINK_COLUMNS = ["Library", "Sample"]
NEW_SAMPLE_COLUMNS = ["Sample", "Project", "Organism"]
BARCODE_COLUMNS = ["Sample Name", "Multiplexing Pool", "Barcode ID"]
OLIGO_COLUMNS = ["Sample Name", "Multiplexing Pool", "Kit", "Feature", "Sequence", "Pattern", "Read"]
PATTERN = "5PNNNNNNNNNN(BC)"


def _url(client: TestClient, route: str) -> str:
    return client.app.url_path_for(f"SampleLinksWorkflow.{route}")  # type: ignore[attr-defined]


class Run:
    """A run of the workflow on the libraries of one request (or of a lab prep)."""

    def __init__(self, client: TestClient, token: str, seq_request: models.SeqRequest | None = None, lab_prep_id: int | None = None):
        self.client = client
        self.token = token
        self.params: dict[str, Any] = {"uuid": str(uuid.uuid4())}
        if seq_request is not None:
            self.params["seq_request_id"] = seq_request.id
        if lab_prep_id is not None:
            self.params["lab_prep_id"] = lab_prep_id

    def begin(self):
        return get(self.client, _url(self.client, "Begin"), self.token, params=self.params)

    def post(self, route: str, data: dict[str, Any]):
        return post_form(self.client, _url(self.client, route), data, token=self.token, params=self.params)

    def select(self, *libraries: models.Library):
        assert self.begin().status_code == 200
        return self.post("SelectLibrariesForm.Submit", {"selected_library_ids": json.dumps([library.id for library in libraries])})

    def links(self, *rows: list[Any]):
        return self.post("LinkTableForm.Submit", spreadsheet_payload(LINK_COLUMNS, list(rows)))

    def confirm(self, delete_sample_ids: str = ""):
        return self.post("ConfirmForm.Submit", {"delete_sample_ids": delete_sample_ids})


class Setup:
    """A request owned by ``user`` with samples s1, s2, s3 of one project."""

    def __init__(self, session: SyncSession, user: models.User):
        self.session = session
        self.user = user
        self.seq_request = create_seq_request(session, user)
        self.project = create_project(session, user)
        self.s1, self.s2, self.s3 = (create_sample(session, user, self.project) for _ in range(3))
        for sample, name in ((self.s1, "Smpl1"), (self.s2, "Smpl2"), (self.s3, "Smpl3")):
            sample.name = name
            session.save(sample, flush=True)
        session.commit()

    def library(
        self, samples: list[models.Sample], library_type: C.LibraryType = C.LibraryType.BULK_RNA_SEQ,
        mux_type: C.MUXType | None = None, mux: list[dict | None] | None = None, pool: str | None = None,
        service_type: C.ServiceType | None = None,
    ) -> models.Library:
        library = create_library(self.session, self.user, self.seq_request)
        library.type, library.mux_type = library_type, mux_type
        if service_type is not None:
            library.service_type = service_type
        if pool is not None:
            library.sample_name = pool
            library.name = f"{pool}_{library_type.identifier}"
        self.session.save(library, flush=True)
        for i, sample in enumerate(samples):
            actions.link_sample_library(self.session, sample.id, library.id, mux=mux[i] if mux else None)
        self.session.commit()
        return library

    def samples(self, library: models.Library) -> dict[str, dict | None]:
        self.session.expire_all()
        library = self.session.get_one(Q.library.select(id=library.id))
        return {link.sample.name: (dict(link.mux) if link.mux else None) for link in library.sample_links}


@pytest.fixture
def setup(session: SyncSession, user) -> Setup:
    return Setup(session, user)


@pytest.fixture
def run(client: TestClient, insider_token: str, setup: Setup) -> Run:
    return Run(client, insider_token, setup.seq_request)


# ── Access ──────────────────────────────────────────────────────────────────


def test_requires_insider(client: TestClient, setup: Setup, user_token: str):
    assert Run(client, user_token, setup.seq_request).begin().status_code == 403


def test_library_query_lists_only_selected_libraries(client: TestClient, setup: Setup, run: Run, insider_token: str):
    selected = setup.library([setup.s1])
    other = setup.library([setup.s2])
    assert run.select(selected).status_code == 200

    response = get(client, _url(client, "query_libraries"), insider_token, params={"uuid": run.params["uuid"]})

    assert response.status_code == 200
    ids = [option["id"] for option in response.json()["options"]]
    assert ids == [selected.id] and other.id not in ids


# ── Link table ──────────────────────────────────────────────────────────────


def test_link_table_starts_with_current_links(setup: Setup, run: Run):
    library = setup.library([setup.s1])

    response = run.select(library)

    assert response.status_code == 200
    assert [row["Library"] for row in spreadsheet_records(response)] == [library.id]
    assert [row["Sample"] for row in spreadsheet_records(response)] == [setup.s1.id]


def test_replace_sample_keeps_orphan_by_default(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    library_b = setup.library([setup.s2])
    run.select(library_a, library_b)

    confirm = run.links([library_a.id, setup.s3.id], [library_b.id, setup.s2.id])

    assert confirm.status_code == 200, confirm.text
    assert "Edit Sample Links (Confirm)" in confirm.text
    assert "Samples left without libraries" in confirm.text and "Smpl1" in confirm.text

    response = run.confirm()

    assert_htmx_redirect(response, f"/seq_requests/{setup.seq_request.id}")
    assert_flash(response, "Sample links saved", "success")
    assert setup.samples(library_a) == {"Smpl3": None}
    assert setup.samples(library_b) == {"Smpl2": None}
    assert setup.session.first(Q.sample.select(id=setup.s1.id)) is not None


def test_checked_orphan_is_deleted(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    library_b = setup.library([setup.s2])
    s1_id = setup.s1.id
    run.select(library_a, library_b)
    run.links([library_a.id, setup.s3.id], [library_b.id, setup.s2.id])

    response = run.confirm(delete_sample_ids=str(s1_id))

    assert_htmx_redirect(response, f"/seq_requests/{setup.seq_request.id}")
    setup.session.expire_all()
    assert setup.session.first(Q.sample.select(id=s1_id)) is None


def test_sample_linked_elsewhere_is_no_orphan(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    setup.library([setup.s1])  # not selected: s1 keeps this library
    library_b = setup.library([setup.s2])
    run.select(library_a, library_b)

    confirm = run.links([library_a.id, setup.s3.id], [library_b.id, setup.s2.id])

    assert confirm.status_code == 200
    assert "Samples left without libraries" not in confirm.text


def test_unmultiplexed_library_has_one_sample(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    run.select(library_a)

    response = run.links([library_a.id, setup.s1.id], [library_a.id, setup.s2.id])

    assert_form_invalid(response, "is not multiplexed")


def test_library_keeps_a_sample(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    library_b = setup.library([setup.s2])
    run.select(library_a, library_b)

    response = run.links([library_a.id, setup.s1.id])

    assert_form_invalid(response, "must keep at least one sample")


def test_duplicate_link_is_invalid(setup: Setup, run: Run):
    library = setup.library([setup.s1, setup.s2], C.LibraryType.TENX_MUX_OLIGO, C.MUXType.TENX_OLIGO, [None, None], pool="PoolA")
    run.select(library)

    response = run.links([library.id, setup.s1.id], [library.id, setup.s1.id])

    assert_form_invalid(response, "more than once")


def test_rejected_sample_cannot_be_linked(setup: Setup, run: Run):
    library = setup.library([setup.s1])
    setup.s2.status = C.SampleStatus.REJECTED
    setup.session.save(setup.s2, flush=True)
    setup.session.commit()
    run.select(library)

    response = run.links([library.id, setup.s2.id])

    assert_form_invalid(response, "is rejected")


# ── New samples ─────────────────────────────────────────────────────────────


def test_new_sample_with_project_organism_and_attributes(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    run.select(library_a)

    new_samples = run.links([library_a.id, "New_Sample_1"])

    assert new_samples.status_code == 200, new_samples.text
    # Prefilled with the project and organism of the library's other samples: none here
    assert spreadsheet_records(new_samples)[0]["Sample"] == "New_Sample_1"

    human = organism(setup.session, "Human")
    attributes = run.post("NewSamplesForm.Submit", spreadsheet_payload(NEW_SAMPLE_COLUMNS, [["New_Sample_1", setup.project.id, human.id]]))
    assert attributes.status_code == 200, attributes.text
    assert "Sample Attributes" in attributes.text

    confirm = run.post("AttributesForm.Submit", spreadsheet_payload(["Sample", "Sex", "Tissue"], [["New_Sample_1", "F", "liver"]]))
    assert confirm.status_code == 200, confirm.text
    assert "New Samples" in confirm.text

    response = run.confirm()

    assert_htmx_redirect(response, f"/seq_requests/{setup.seq_request.id}")
    assert setup.samples(library_a) == {"New_Sample_1": None}
    sample = setup.session.get_one(Q.sample.select(name="New_Sample_1", project_id=setup.project.id))
    assert sample.organism_id == human.id
    # Pooled-library requests have no sample specimens
    assert sample.status is None
    assert {attribute.name: attribute.value for attribute in sample.attributes} == {"sex": "female", "tissue": "liver"}


def test_new_name_of_project_sample_links_that_sample(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    library_b = setup.library([setup.s2])
    run.select(library_a, library_b)
    run.links([library_a.id, "Smpl3"], [library_b.id, setup.s2.id])

    confirm = run.post(
        "NewSamplesForm.Submit",
        spreadsheet_payload(NEW_SAMPLE_COLUMNS, [["Smpl3", setup.project.id, setup.s3.organism_id]]),
    )

    # No attributes step: the sample has its own
    assert confirm.status_code == 200, confirm.text
    assert "Edit Sample Links (Confirm)" in confirm.text and "reused" in confirm.text
    run.confirm()
    assert setup.samples(library_a) == {"Smpl3": None}
    assert setup.session.count(Q.sample.select(name="Smpl3", project_id=setup.project.id)) == 1


def test_new_name_of_project_sample_needs_its_organism(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    run.select(library_a)
    run.links([library_a.id, "Smpl3"])
    mouse = organism(setup.session, "Mouse")

    response = run.post("NewSamplesForm.Submit", spreadsheet_payload(NEW_SAMPLE_COLUMNS, [["Smpl3", setup.project.id, mouse.id]]))

    assert_form_invalid(response, "is recorded as")


# ── Multiplexing ────────────────────────────────────────────────────────────


@pytest.fixture
def flex(setup: Setup) -> tuple[models.Library, models.Library]:
    """Flex gene expression + antibody capture libraries of pool 'PoolA' with Smpl1 and Smpl2."""
    gex = setup.library(
        [setup.s1, setup.s2], C.LibraryType.TENX_SC_GEX_FLEX, C.MUXType.TENX_FLEX_PROBE,
        [{"barcode": "BC001"}, {"barcode": "BC002"}], pool="PoolA", service_type=C.ServiceType.TENX_SC_16_PLEX_FLEX,
    )
    abc = setup.library(
        [setup.s1, setup.s2], C.LibraryType.TENX_SC_ABC_FLEX, C.MUXType.TENX_FLEX_PROBE,
        [{"barcode": "AB001"}, {"barcode": "AB002"}], pool="PoolA", service_type=C.ServiceType.TENX_SC_16_PLEX_FLEX,
    )
    return gex, abc


def test_flex_step_adds_sample_to_pool(setup: Setup, run: Run, flex):
    gex, abc = flex
    run.select(gex, abc)

    step = run.links(
        [gex.id, setup.s1.id], [gex.id, setup.s2.id], [gex.id, setup.s3.id],
        [abc.id, setup.s1.id], [abc.id, setup.s2.id], [abc.id, setup.s3.id],
    )

    assert step.status_code == 200, step.text
    assert "Flex Multiplexing" in step.text
    # A row per sample in the pool, with the gene expression barcodes of the links that stay
    assert [(row["Sample Name"], row["Barcode ID"]) for row in spreadsheet_records(step)] == [
        ("Smpl1", "BC001"), ("Smpl2", "BC002"), ("Smpl3", ""),
    ]

    confirm = run.post("FlexMuxForm.Submit", spreadsheet_payload(BARCODE_COLUMNS, [
        ["Smpl1", "PoolA", "BC001"], ["Smpl2", "PoolA", "2"], ["Smpl3", "PoolA", "bc3"],
    ]))
    assert confirm.status_code == 200, confirm.text
    run.confirm()

    assert setup.samples(gex) == {"Smpl1": {"barcode": "BC001"}, "Smpl2": {"barcode": "BC002"}, "Smpl3": {"barcode": "BC003"}}
    assert setup.samples(abc) == {"Smpl1": {"barcode": "AB001"}, "Smpl2": {"barcode": "AB002"}, "Smpl3": {"barcode": "AB003"}}


def test_flex_duplicate_barcode_is_invalid(setup: Setup, run: Run, flex):
    gex, abc = flex
    run.select(gex, abc)
    run.links([gex.id, setup.s1.id], [gex.id, setup.s2.id], [abc.id, setup.s1.id], [abc.id, setup.s2.id])

    response = run.post("FlexMuxForm.Submit", spreadsheet_payload(BARCODE_COLUMNS, [
        ["Smpl1", "PoolA", "BC001"], ["Smpl2", "PoolA", "BC001"],
    ]))

    assert_form_invalid(response, "Duplicate 'Barcode ID'")


def test_oligo_step_changes_mux(setup: Setup, run: Run):
    library = setup.library(
        [setup.s1, setup.s2], C.LibraryType.TENX_MUX_OLIGO, C.MUXType.TENX_OLIGO,
        [{"barcode": "ACGTACGTACGTACG", "pattern": PATTERN, "read": "R2"}, {"barcode": "TTTTACGTACGTACG", "pattern": PATTERN, "read": "R2"}],
        pool="PoolA",
    )
    run.select(library)

    step = run.links([library.id, setup.s1.id], [library.id, setup.s2.id])
    assert step.status_code == 200, step.text
    assert "Oligo Multiplexing" in step.text

    confirm = run.post("OligoMuxForm.Submit", spreadsheet_payload(OLIGO_COLUMNS, [
        ["Smpl1", "PoolA", None, None, "ACGTACGTACGTACG", PATTERN, "R2"],
        ["Smpl2", "PoolA", None, None, "GGGGACGTACGTACG", PATTERN, "R2"],
    ]))
    assert confirm.status_code == 200, confirm.text
    assert "mux changed" in confirm.text
    run.confirm()

    assert setup.samples(library)["Smpl2"] == {"barcode": "GGGGACGTACGTACG", "pattern": PATTERN, "read": "R2"}


HASHTAG_1, HASHTAG_2 = "GTCAACTCTTTAGCG", "TGATGGCCTATTGGG"
OCM_ABC_OLIGO_COLUMNS = ["Sample Name", "Multiplexing Pool", "OCM Barcode", "Kit", "Feature", "Sequence", "Pattern", "Read"]


def test_ocm_abc_hashing_steps_add_sample_to_pool(setup: Setup, run: Run):
    """On-chip + antibody hashing (TENX_OCM_ABC_HASH): the on-chip step, then the hashtag step; a hashtag is unique per
    on-chip channel, the channel's barcode is shared by its hashed samples."""
    mux = [
        {"ocm_barcode": "OB1", "barcode": HASHTAG_1, "pattern": PATTERN, "read": "R2"},
        {"ocm_barcode": "OB1", "barcode": HASHTAG_2, "pattern": PATTERN, "read": "R2"},
    ]
    gex = setup.library([setup.s1, setup.s2], C.LibraryType.TENX_SC_GEX_3PRIME, C.MUXType.TENX_OCM_ABC_HASH, mux, pool="PoolA")
    abc = setup.library([setup.s1, setup.s2], C.LibraryType.TENX_ANTIBODY_CAPTURE, C.MUXType.TENX_OCM_ABC_HASH, mux, pool="PoolA")
    run.select(gex, abc)

    ocm_step = run.links(
        [gex.id, setup.s1.id], [gex.id, setup.s2.id], [gex.id, setup.s3.id],
        [abc.id, setup.s1.id], [abc.id, setup.s2.id], [abc.id, setup.s3.id],
    )
    assert ocm_step.status_code == 200, ocm_step.text
    assert [(row["Sample Name"], row["Barcode ID"]) for row in spreadsheet_records(ocm_step)] == [
        ("Smpl1", "OB1"), ("Smpl2", "OB1"), ("Smpl3", ""),
    ]

    oligo_step = run.post("OCMMuxForm.Submit", spreadsheet_payload(BARCODE_COLUMNS, [
        ["Smpl1", "PoolA", "OB1"], ["Smpl2", "PoolA", "OB1"], ["Smpl3", "PoolA", "2"],
    ]))
    assert oligo_step.status_code == 200, oligo_step.text
    assert [(row["Sample Name"], row["OCM Barcode"], row["Sequence"]) for row in spreadsheet_records(oligo_step)] == [
        ("Smpl1", "OB1", HASHTAG_1), ("Smpl2", "OB1", HASHTAG_2), ("Smpl3", "OB2", ""),
    ]

    def oligo_rows(hashtags: list[str]) -> dict[str, str]:
        return spreadsheet_payload(OCM_ABC_OLIGO_COLUMNS, [
            [name, "PoolA", ocm, None, None, hashtag, PATTERN, "R2"]
            for name, ocm, hashtag in zip(["Smpl1", "Smpl2", "Smpl3"], ["OB1", "OB1", "OB2"], hashtags)
        ])

    assert_form_invalid(run.post("OligoMuxForm.Submit", oligo_rows([HASHTAG_1, HASHTAG_1, HASHTAG_2])), "Definitions must be unique for each sample.")
    # Smpl3 has Smpl1's hashtag in another channel
    confirm = run.post("OligoMuxForm.Submit", oligo_rows([HASHTAG_1, HASHTAG_2, HASHTAG_1]))
    assert confirm.status_code == 200, confirm.text
    run.confirm()

    for library in (gex, abc):
        assert setup.samples(library) == {
            "Smpl1": mux[0], "Smpl2": mux[1],
            "Smpl3": {"ocm_barcode": "OB2", "barcode": HASHTAG_1, "pattern": PATTERN, "read": "R2"},
        }


def test_ocm_abc_hashing_channel_change_is_a_mux_change(setup: Setup, run: Run):
    mux = [{"ocm_barcode": "OB1", "barcode": HASHTAG_1, "pattern": PATTERN, "read": "R2"}]
    library = setup.library([setup.s1], C.LibraryType.TENX_SC_GEX_3PRIME, C.MUXType.TENX_OCM_ABC_HASH, mux, pool="PoolA")
    run.select(library)
    run.links([library.id, setup.s1.id])
    run.post("OCMMuxForm.Submit", spreadsheet_payload(BARCODE_COLUMNS, [["Smpl1", "PoolA", "OB3"]]))

    confirm = run.post("OligoMuxForm.Submit", spreadsheet_payload(OCM_ABC_OLIGO_COLUMNS, [
        ["Smpl1", "PoolA", "OB3", None, None, HASHTAG_1, PATTERN, "R2"],
    ]))
    assert confirm.status_code == 200, confirm.text
    assert "mux changed" in confirm.text
    run.confirm()

    assert setup.samples(library) == {"Smpl1": {"ocm_barcode": "OB3", "barcode": HASHTAG_1, "pattern": PATTERN, "read": "R2"}}


def test_unmultiplexed_libraries_skip_mux_steps(setup: Setup, run: Run):
    library = setup.library([setup.s1])
    run.select(library)

    response = run.links([library.id, setup.s2.id])

    assert "Edit Sample Links (Confirm)" in response.text


# ── Confirmation ────────────────────────────────────────────────────────────


def test_links_changed_meanwhile_are_not_overwritten(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    run.select(library_a)
    run.links([library_a.id, setup.s3.id])
    # Someone else changes the library's samples before the confirmation
    actions.link_sample_library(setup.session, setup.s2.id, library_a.id)
    setup.session.commit()

    response = run.confirm()

    assert_form_invalid(response, "changed since this edit started")
    assert setup.samples(library_a) == {"Smpl1": None, "Smpl2": None}


def _overview(response) -> dict:
    match = re.search(r'<script type="application/json" id="sample-links-overview-data">(.*?)</script>', response.text, re.DOTALL)
    assert match is not None, "no overview in response"
    return json.loads(match.group(1))


def test_confirm_overview_shows_changed_links(setup: Setup, run: Run):
    library_a = setup.library([setup.s1])
    library_b = setup.library([setup.s2])
    library_c = setup.library([setup.s3])  # unchanged: not in the overview
    run.select(library_a, library_b, library_c)

    confirm = run.links([library_a.id, setup.s2.id], [library_b.id, "New_Sample_1"], [library_c.id, setup.s3.id])
    assert confirm.status_code == 200, confirm.text
    confirm = run.post("NewSamplesForm.Submit", spreadsheet_payload(NEW_SAMPLE_COLUMNS, [["New_Sample_1", setup.project.id, organism(setup.session, "Human").id]]))
    confirm = run.post("AttributesForm.Submit", spreadsheet_payload(["Sample"], [["New_Sample_1"]]))
    assert confirm.status_code == 200, confirm.text

    graph = _overview(confirm)
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert [column["kind"] for column in graph["columns"]] == ["project", "sample", "library"]
    assert {node["ref"] for node in nodes.values() if node["kind"] == "library"} == {library_a.id, library_b.id}
    new = next(node for node in nodes.values() if node["label"] == "New_Sample_1")
    assert new.get("nolink") and new["aside"] == "new"
    changes = {(nodes[e["source"]]["label"], nodes[e["target"]]["label"]): e.get("change") for e in graph["edges"]}
    assert changes[("Smpl1", library_a.name)] == "removed"
    assert changes[("Smpl2", library_a.name)] == "added"
    assert changes[("Smpl2", library_b.name)] == "removed"
    assert changes[("New_Sample_1", library_b.name)] == "added"
    assert changes[(setup.project.title, "New_Sample_1")] == "added"
    assert changes[(setup.project.title, "Smpl1")] is None


# ── Context ─────────────────────────────────────────────────────────────────


def test_lab_prep_context_selects_only_its_libraries(client: TestClient, session: SyncSession, setup: Setup, insider_token: str, user):
    lab_prep = create_lab_prep(session, user)
    in_prep = setup.library([setup.s1])
    outside = setup.library([setup.s2])
    in_prep.lab_prep_id = lab_prep.id
    session.save(in_prep, flush=True)
    session.commit()

    run = Run(client, insider_token, lab_prep_id=lab_prep.id)
    begun = run.begin()
    assert begun.status_code == 200
    assert f"lab_prep_id={lab_prep.id}" in begun.text

    assert run.post("SelectLibrariesForm.Submit", {"selected_library_ids": json.dumps([outside.id])}).status_code == 404
    response = run.post("SelectLibrariesForm.Submit", {"selected_library_ids": json.dumps([in_prep.id])})
    assert response.status_code == 200, response.text
    assert [row["Library"] for row in spreadsheet_records(response)] == [in_prep.id]


def test_request_context_rejects_other_libraries(client: TestClient, session: SyncSession, setup: Setup, run: Run, user):
    other = create_library(session, user, create_seq_request(session, user))
    session.commit()
    assert run.begin().status_code == 200

    response = run.post("SelectLibrariesForm.Submit", {"selected_library_ids": json.dumps([other.id])})

    assert response.status_code == 404


def test_selection_is_listed_by_id(setup: Setup, run: Run):
    """Rows are by library id, not in selection order."""
    first, second = setup.library([setup.s1]), setup.library([setup.s2])

    response = run.select(second, first)

    assert response.status_code == 200, response.text
    assert [row["Library"] for row in spreadsheet_records(response)] == [first.id, second.id]
