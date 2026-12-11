"""LibraryAnnotationWorkflow: sample organisms (aliases, new unverified organisms, existing samples)."""

from opengsync_db import SyncSession, models, queries as Q, categories as C

from ....db.create_units import create_seq_request, organism
from ._workflow import AnnotationWorkflow, HUMAN, MOUSE, spreadsheet


def _organisms_by_sample(session: SyncSession, project_id: int) -> dict[str, models.Organism]:
    session.expire_all()
    return {s.name: s.organism for s in session.get_all(Q.sample.select(project_id=project_id), limit=None)}


def test_aliases_resolve_and_new_organism_created_on_completion(client, session: SyncSession, user, user_token):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES)
    session.commit()

    wf = AnnotationWorkflow(client, user_token, seq_request.id)
    wf.begin()
    wf.project("Organism Alias Project")
    wf.samples([
        ["Sample_A", "hg38"], ["Sample_B", "mus musculus"], ["Sample_C", "10090"],
        ["Sample_D", "Axolotl"], ["Sample_E", " axolotl "],
    ])
    wf.attributes(["Sample_A", "Sample_B", "Sample_C", "Sample_D", "Sample_E"])
    wf.service(C.ServiceType.BULK_RNA_SEQ, next_step="complete-s-a-s")
    # Nothing is created before completion, so an abandoned submission leaves no organism behind
    session.expire_all()
    assert session.first(Q.organism.select(name="Axolotl")) is None

    wf.complete()
    wf.assert_cleaned_up()

    project = session.first(Q.project.select(title="Organism Alias Project"))
    assert project is not None
    organisms = _organisms_by_sample(session, project.id)
    assert {name: o.name for name, o in organisms.items()} == {
        "Sample_A": HUMAN, "Sample_B": MOUSE, "Sample_C": MOUSE, "Sample_D": "Axolotl", "Sample_E": "Axolotl",
    }
    # Both spellings resolve to one new, unverified organism
    axolotl = organisms["Sample_D"]
    assert organisms["Sample_E"].id == axolotl.id
    assert not axolotl.verified and axolotl.tax_id is None
    assert len(session.get_all(Q.organism.select(name="Axolotl"), limit=None)) == 1


def test_abandoned_submission_creates_no_organism(client, session: SyncSession, user, user_token):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES)
    session.commit()

    wf = AnnotationWorkflow(client, user_token, seq_request.id)
    wf.begin()
    wf.project("Abandoned Organism Project")
    wf.samples([["Sample_A", "Tardigrade"]])
    wf.attributes(["Sample_A"])

    session.expire_all()
    assert session.first(Q.organism.select(name="Tardigrade")) is None


def test_existing_sample_keeps_its_organism(client, session: SyncSession, user, user_token):
    project = session.save(Q.project.create(title="Existing Organism Project", description="existing", owner_id=user.id), flush=True)
    session.save(Q.sample.create(name="Known_1", project_id=project.id, owner_id=user.id, status=C.SampleStatus.DRAFT, organism_id=organism(session, HUMAN).id), flush=True)
    session.save(Q.sample.create(name="Community_1", project_id=project.id, owner_id=user.id, status=C.SampleStatus.DRAFT, organism_id=organism(session, "Metagenome").id), flush=True)
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES)
    session.commit()

    wf = AnnotationWorkflow(client, user_token, seq_request.id)
    wf.begin()
    wf.post("project-select", {"project": str(project.id)}, next_step="sample-annotation")
    response = wf.post("sample-annotation", spreadsheet(
        ["Sample Name", "Organism"], [["Known_1", MOUSE], ["Community_1", MOUSE]],
    ), status=202)
    text = response.text.replace("&#39;", "'")
    # Every organism is kept, also the Metagenome of the samples the migration could not place
    assert "Sample 'Known_1' is recorded as 'Human', not 'Mouse'." in text
    assert "Sample 'Community_1' is recorded as 'Metagenome', not 'Mouse'." in text

    # An alias of the recorded organism is fine
    wf.samples([["Known_1", "hg38"], ["Community_1", "metatranscriptome"]])
    wf.attributes(["Known_1", "Community_1"])
    wf.service(C.ServiceType.BULK_RNA_SEQ, next_step="complete-s-a-s")
    wf.complete()

    organisms = _organisms_by_sample(session, project.id)
    assert {name: o.name for name, o in organisms.items()} == {"Known_1": HUMAN, "Community_1": "Metagenome"}


def test_organism_must_be_named(client, session: SyncSession, user, user_token):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES)
    session.commit()

    wf = AnnotationWorkflow(client, user_token, seq_request.id)
    wf.begin()
    wf.project("Unnamed Organism Project")
    for text in ("Unknown", "other", "N/A", "??"):
        response = wf.post("sample-annotation", spreadsheet(["Sample Name", "Organism"], [["Sample_A", text]]), status=202)
        assert f"'{text}' is not an organism." in response.text.replace("&#39;", "'")
    session.expire_all()
    assert session.first(Q.organism.select(name="Unknown")) is None
