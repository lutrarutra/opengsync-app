"""LibraryAnnotationWorkflow: pooled libraries, 10X 3' GEX multiplexed on two levels: on-chip multiplexing (OCM) and
antibody-based cell hashing within each on-chip channel (TENX_OCM_ABC_HASH)."""

from opengsync_db import SyncSession, categories as C

from ....db.create_units import create_seq_request
from ._workflow import (
    AnnotationWorkflow, HUMAN, BARCODE_COLUMNS, pool_mapping, libraries_by_name, linked_samples, spreadsheet,
    assert_features_only_on_abc_libraries,
)

L = C.LibraryType

SAMPLES = ["Chip1_A1", "Chip1_A2", "Chip1_B1", "Chip1_B2", "Chip2_A1", "Chip2_A2"]
POOLS = {s: s.split("_")[0] for s in SAMPLES}
OCM = {"Chip1_A1": "OB1", "Chip1_A2": "OB1", "Chip1_B1": "OB2", "Chip1_B2": "OB2", "Chip2_A1": "OB1", "Chip2_A2": "OB1"}
HASHTAGS = {
    "Chip1_A1": "GTCAACTCTTTAGCG", "Chip1_A2": "TGATGGCCTATTGGG",
    "Chip1_B1": "GTCAACTCTTTAGCG", "Chip1_B2": "TGATGGCCTATTGGG",
    "Chip2_A1": "GTCAACTCTTTAGCG", "Chip2_A2": "TGATGGCCTATTGGG",
}
PATTERN = "5PNNNNNNNNNN(BC)"


def test_pooled_10x_3p_ocm_abc_hashing_annotation(
    client, session: SyncSession, user, user_token,
):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.POOLED_LIBRARIES)
    session.commit()

    wf = AnnotationWorkflow(client, user_token, seq_request.id)
    wf.begin()
    wf.project("10X 3' OCM + ABC hashing pooled libraries")
    wf.samples([[s, HUMAN] for s in SAMPLES])
    wf.attributes(SAMPLES)

    wf.service(
        C.ServiceType.TENX_SC_GEX_3PRIME,
        next_step="define-multiplexed-samples",
        optional_assays__antibody_capture="on",
        optional_assays__antibody_capture_kit="TotalSeq-B",
        optional_assays__antibody_multiplexing="on",
        additional_services__ocm_multiplexing="on",
    )
    wf.post("define-multiplexed-samples", spreadsheet(
        ["Sample Name", "Multiplexing Pool"], [[s, POOLS[s]] for s in SAMPLES],
    ), next_step="o-c-m-annotation")

    wf.post("o-c-m-annotation", spreadsheet(
        ["Sample Name", "Multiplexing Pool", "Barcode ID"], [[s, POOLS[s], OCM[s]] for s in SAMPLES],
    ), next_step="oligo-mux-annotation")
    wf.post("oligo-mux-annotation", spreadsheet(
        ["Sample Name", "Multiplexing Pool", "OCM Barcode", "Kit", "Feature", "Sequence", "Pattern", "Read"],
        [[s, POOLS[s], OCM[s], "", "", HASHTAGS[s], PATTERN, "R2"] for s in SAMPLES],
    ), next_step="pooled-library-annotation")

    gex = L.TENX_SC_GEX_3PRIME.identifier
    abc = L.TENX_ANTIBODY_CAPTURE.identifier
    library_names = [f"{chip}_{t}" for chip in ["Chip1", "Chip2"] for t in [gex, abc]]
    wf.post("pooled-library-annotation", spreadsheet(
        ["Library Name", "Pool"], [[name, "OCM_ABC_Pool"] for name in library_names],
    ), next_step="pool-mapping")
    wf.post("pool-mapping", pool_mapping(["OCM_ABC_Pool"]), next_step="barcode-input")

    sequences = {name: seq for name, seq in zip(library_names, ["ACGTACGT", "TGCATGCA", "GGAACCTT", "CCTTGGAA"])}
    wf.post("barcode-input", spreadsheet(BARCODE_COLUMNS, [
        [name, "", "", "", seq, "", "", "AGCTAGCT"] for name, seq in sequences.items()
    ]), next_step="barcode-match")
    wf.post("barcode-match", {
        "i7_kit": "0", "i7_option": "forward", "i7_primer": "AATGATACGGCGACCACCGA",
        "i5_kit": "0", "i5_option": "forward", "i5_primer": "CAAGCAGAAGACGGCATACGA",
    }, next_step="feature-annotation")

    wf.post("feature-annotation", spreadsheet(
        ["Sample", "Kit", "Identifier", "Feature", "Sequence", "Pattern", "Read"],
        [["", "", "", "CD3", "CTCATTGTAACTCCT", PATTERN, "R2"]],
    ), next_step="library-protocol-annotation")
    wf.protocols()

    wf.complete()
    wf.assert_cleaned_up()

    libraries = libraries_by_name(session, seq_request.id)
    assert set(libraries) == set(library_names)
    for name, library in libraries.items():
        assert library.mux_type == C.MUXType.TENX_OCM_ABC_HASH
        chip = name.split("_")[0]
        assert linked_samples(library) == {
            s: {"ocm_barcode": OCM[s], "barcode": HASHTAGS[s], "pattern": PATTERN, "read": "R2"}
            for s in SAMPLES if POOLS[s] == chip
        }
    assert_features_only_on_abc_libraries(libraries)
