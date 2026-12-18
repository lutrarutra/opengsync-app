"""LibraryAnnotationWorkflow: raw samples, 10X 3' GEX multiplexed on two levels: on-chip multiplexing (OCM) and
antibody-based cell hashing within each on-chip channel (TENX_OCM_ABC_HASH)."""

from opengsync_db import SyncSession, categories as C

from ....db.create_units import create_seq_request
from ._workflow import (
    AnnotationWorkflow, HUMAN, libraries_by_name, linked_samples, spreadsheet, spreadsheet_records,
    assert_features_only_on_abc_libraries,
)

L = C.LibraryType

SAMPLES = ["Hash_A1", "Hash_A2", "Hash_A3", "Hash_B1", "Hash_B2", "Hash_B3"]
# Two on-chip channels of three hashed samples each
OCM = {"Hash_A1": "OB1", "Hash_A2": "OB1", "Hash_A3": "OB1", "Hash_B1": "OB2", "Hash_B2": "OB2", "Hash_B3": "OB2"}
# The same three hashtags in both channels
HASHTAGS = {
    "Hash_A1": "GTCAACTCTTTAGCG", "Hash_A2": "TGATGGCCTATTGGG", "Hash_A3": "TTCCGCCTCTCTTTG",
    "Hash_B1": "GTCAACTCTTTAGCG", "Hash_B2": "TGATGGCCTATTGGG", "Hash_B3": "TTCCGCCTCTCTTTG",
}
PATTERN = "5PNNNNNNNNNN(BC)"
OCM_COLUMNS = ["Sample Name", "Multiplexing Pool", "Barcode ID"]
OLIGO_COLUMNS = ["Sample Name", "Multiplexing Pool", "OCM Barcode", "Kit", "Feature", "Sequence", "Pattern", "Read"]


def test_raw_10x_3p_ocm_abc_hashing_annotation(
    client, session: SyncSession, user, user_token,
):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES)
    session.commit()

    wf = AnnotationWorkflow(client, user_token, seq_request.id)
    wf.begin()
    wf.project("10X 3' OCM + ABC hashing raw samples")
    wf.samples([[s, HUMAN] for s in SAMPLES])
    wf.attributes(SAMPLES)

    wf.service(
        C.ServiceType.TENX_SC_GEX_3PRIME,
        next_step="define-multiplexed-samples",
        optional_assays__antibody_capture="on",
        optional_assays__antibody_capture_kit="TotalSeq-A",
        optional_assays__antibody_multiplexing="on",
        additional_services__ocm_multiplexing="on",
    )

    # The on-chip step comes first, also for raw samples: the customer knows which hashed samples share a channel
    ocm_step = wf.post("define-multiplexed-samples", spreadsheet(
        ["Sample Name", "Multiplexing Pool"], [[s, "Well_1"] for s in SAMPLES],
    ), next_step="o-c-m-annotation")
    assert [record["Sample Name"] for record in spreadsheet_records(ocm_step)] == SAMPLES

    wf.post("o-c-m-annotation", spreadsheet(
        OCM_COLUMNS, [[s, "Well_1", "OB5" if s == "Hash_B3" else OCM[s]] for s in SAMPLES],
    ), status=202)  # only OB1-OB4 exist
    # Hashed samples share their channel's barcode
    oligo_step = wf.post("o-c-m-annotation", spreadsheet(
        OCM_COLUMNS, [[s, "Well_1", OCM[s].lower()] for s in SAMPLES],
    ), next_step="oligo-mux-annotation")
    # The hashtag step shows each sample's channel, read only
    assert {record["Sample Name"]: record["OCM Barcode"] for record in spreadsheet_records(oligo_step)} == OCM

    duplicate = dict(HASHTAGS, Hash_A2=HASHTAGS["Hash_A1"])
    wf.post("oligo-mux-annotation", spreadsheet(
        OLIGO_COLUMNS, [[s, "Well_1", OCM[s], "", "", duplicate[s], PATTERN, "R2"] for s in SAMPLES],
    ), status=202)  # a hashtag twice in one channel
    # The same hashtag in different channels
    wf.post("oligo-mux-annotation", spreadsheet(
        OLIGO_COLUMNS, [[s, "Well_1", OCM[s], "", "", HASHTAGS[s], PATTERN, "R2"] for s in SAMPLES],
    ), next_step="feature-annotation")

    wf.post("feature-annotation", spreadsheet(
        ["Sample", "Kit", "Identifier", "Feature", "Sequence", "Pattern", "Read"],
        [["Well_1 [new]", "", "", "CD45", "TCCCTTGCGATTTAC", PATTERN, "R2"]],
    ), next_step="complete-s-a-s")

    wf.complete()
    wf.assert_cleaned_up()

    libraries = libraries_by_name(session, seq_request.id)
    gex = f"Well_1_{L.TENX_SC_GEX_3PRIME.identifier}"
    abc = f"Well_1_{L.TENX_ANTIBODY_CAPTURE.identifier}"
    assert set(libraries) == {gex, abc}
    for name in [gex, abc]:
        assert libraries[name].mux_type == C.MUXType.TENX_OCM_ABC_HASH
        assert libraries[name].is_mux_library()
        assert linked_samples(libraries[name]) == {
            s: {"ocm_barcode": OCM[s], "barcode": HASHTAGS[s], "pattern": PATTERN, "read": "R2"} for s in SAMPLES
        }
    assert [f.name for f in libraries[abc].features] == ["CD45"]
    assert_features_only_on_abc_libraries(libraries)


def test_ocm_abc_hashing_needs_antibody_capture(
    client, session: SyncSession, user, user_token,
):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES)
    session.commit()

    wf = AnnotationWorkflow(client, user_token, seq_request.id)
    wf.begin()
    wf.project("10X 3' OCM + ABC hashing without antibody capture")
    wf.samples([["Hash_1", HUMAN]])
    wf.attributes(["Hash_1"])

    wf.service(
        C.ServiceType.TENX_SC_GEX_3PRIME,
        status=202,
        optional_assays__antibody_multiplexing="on",
        additional_services__ocm_multiplexing="on",
    )


FEATURE_COLUMNS = ["Sample", "Kit", "Identifier", "Feature", "Sequence", "Pattern", "Read"]


def test_ocm_abc_hashing_without_protein_features(
    client, session: SyncSession, user, user_token,
):
    """With antibody hashing the protein feature list is optional: the antibody capture library may carry hashtags only."""
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES)
    session.commit()

    wf = AnnotationWorkflow(client, user_token, seq_request.id)
    wf.begin()
    wf.project("10X 3' OCM + ABC hashing, hashtags only")
    wf.samples([[s, HUMAN] for s in SAMPLES])
    wf.attributes(SAMPLES)
    wf.service(
        C.ServiceType.TENX_SC_GEX_3PRIME,
        next_step="define-multiplexed-samples",
        optional_assays__antibody_capture="on",
        optional_assays__antibody_capture_kit="TotalSeq-A",
        optional_assays__antibody_multiplexing="on",
        additional_services__ocm_multiplexing="on",
    )
    wf.post("define-multiplexed-samples", spreadsheet(
        ["Sample Name", "Multiplexing Pool"], [[s, "Well_1"] for s in SAMPLES],
    ), next_step="o-c-m-annotation")
    wf.post("o-c-m-annotation", spreadsheet(
        OCM_COLUMNS, [[s, "Well_1", OCM[s]] for s in SAMPLES],
    ), next_step="oligo-mux-annotation")
    wf.post("oligo-mux-annotation", spreadsheet(
        OLIGO_COLUMNS, [[s, "Well_1", OCM[s], "", "", HASHTAGS[s], PATTERN, "R2"] for s in SAMPLES],
    ), next_step="feature-annotation")

    # An entered feature first, then cleared again: the empty sheet replaces it
    wf.post("feature-annotation", spreadsheet(
        FEATURE_COLUMNS, [["", "", "", "CD45", "TCCCTTGCGATTTAC", PATTERN, "R2"]],
    ), next_step="complete-s-a-s")
    wf.post("feature-annotation", spreadsheet(FEATURE_COLUMNS, [[""] * len(FEATURE_COLUMNS)] * 3), next_step="complete-s-a-s")

    wf.complete()
    wf.assert_cleaned_up()

    libraries = libraries_by_name(session, seq_request.id)
    abc = f"Well_1_{L.TENX_ANTIBODY_CAPTURE.identifier}"
    assert libraries[abc].mux_type == C.MUXType.TENX_OCM_ABC_HASH
    assert linked_samples(libraries[abc]) == {
        s: {"ocm_barcode": OCM[s], "barcode": HASHTAGS[s], "pattern": PATTERN, "read": "R2"} for s in SAMPLES
    }
    assert all(library.features == [] for library in libraries.values())
