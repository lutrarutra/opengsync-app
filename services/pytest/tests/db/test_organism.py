"""Organisms: aliases resolve to one organism, unknown names become unverified organisms, merging moves samples and
aliases, organisms with samples cannot be deleted, and same-named samples folded together keep a specific organism."""
import pytest
import sqlalchemy as sa

from opengsync_db import SyncSession, actions, exceptions, models, queries as Q

from .create_units import create_user, create_project, create_sample, create_seq_request, create_library, organism


def test_normalize_ignores_case_spaces_and_punctuation():
    assert Q.organism.normalize("Homo_sapiens") == Q.organism.normalize("  H o m o sapiens ") == "homosapiens"
    assert Q.organism.normalize("SARS-CoV-2") == Q.organism.normalize("sarscov2")
    assert Q.organism.normalize("E. coli") == "ecoli"
    assert Q.organism.normalize("--") == ""


def test_create_stores_names_as_aliases_once():
    created = Q.organism.create(name="Pig", scientific_name="Sus scrofa", tax_id=9823, aliases=["porcine", "PIG", "Porcine"])
    assert sorted(alias.key for alias in created.aliases) == ["pig", "porcine", "susscrofa"]


def test_resolve_by_alias_name_and_tax_id(session: SyncSession):
    human, mouse = organism(session, "Human"), organism(session, "Mouse")
    resolved = actions.resolve_organisms(session, ["hg38", "Homo sapiens", " HUMAN ", "9606", "mm10", "10090", "axolotl", "123"])
    assert resolved == {
        "hg38": human.id, "Homo sapiens": human.id, " HUMAN ": human.id, "9606": human.id,
        "mm10": mouse.id, "10090": mouse.id,
    }


def test_get_or_create_organism_creates_one_unverified_organism(session: SyncSession):
    created = actions.get_or_create_organism(session, " Axolotl ")
    assert (created.name, created.verified, created.tax_id, created.scientific_name) == ("Axolotl", False, None, None)
    assert actions.get_or_create_organism(session, "axolotl").id == created.id
    assert actions.get_or_create_organism(session, "hg38").id == organism(session, "Human").id
    with pytest.raises(exceptions.InvalidValue):
        actions.get_or_create_organism(session, " - ")


def test_mixed_organism_without_tax_id_or_scientific_name(session: SyncSession):
    mixed = session.save(Q.organism.create(name="Human-Mouse", verified=True, aliases=["PDX"]), flush=True)
    assert mixed.tax_id is None and mixed.scientific_name is None
    assert actions.resolve_organisms(session, ["human-mouse", "pdx"]) == {"human-mouse": mixed.id, "pdx": mixed.id}
    # the order variant is another key until staff merge it
    assert "Mouse-Human" not in actions.resolve_organisms(session, ["Mouse-Human"])


def test_an_alias_belongs_to_one_organism(session: SyncSession):
    human, mouse = organism(session, "Human"), organism(session, "Mouse")
    with pytest.raises(exceptions.NotUniqueValue):
        actions.add_organism_alias(session, mouse, "HG-38")
    assert actions.add_organism_alias(session, human, "hg38") is None  # already its alias
    assert actions.add_organism_alias(session, human, "T2T-CHM13") is not None
    assert actions.resolve_organisms(session, ["t2t chm13"]) == {"t2t chm13": human.id}


def test_names_cannot_be_removed_as_aliases(session: SyncSession):
    human = organism(session, "Human")
    with pytest.raises(exceptions.InvalidOperation):
        actions.remove_organism_alias(session, human, "homosapiens")
    actions.remove_organism_alias(session, human, "hg38")
    assert actions.resolve_organisms(session, ["hg38"]) == {}
    with pytest.raises(exceptions.NotFoundException):
        actions.remove_organism_alias(session, human, "mm10")


def test_merge_moves_samples_and_aliases_and_takes_tax_id(session: SyncSession):
    user = create_user(session)
    project = create_project(session, user)
    target = session.save(Q.organism.create(name="Pig", verified=True), flush=True)
    source = actions.get_or_create_organism(session, "Sus scrofa domesticus")
    source.tax_id = 9825
    actions.add_organism_alias(session, source, "porcine")
    sample = create_sample(session, user, project, organism_name="Sus scrofa domesticus")
    session.commit()
    source_id = source.id

    merged = actions.merge_organisms(session, organism_dst=target, organism_src=source)
    session.commit()
    session.expire_all()

    assert session.get(models.Organism, source_id) is None
    assert session.get_one(Q.sample.select(id=sample.id)).organism_id == target.id
    assert merged.tax_id == 9825
    assert actions.resolve_organisms(session, ["sus scrofa domesticus", "porcine", "pig"]) == {
        "sus scrofa domesticus": target.id, "porcine": target.id, "pig": target.id,
    }
    with pytest.raises(exceptions.InvalidOperation):
        actions.merge_organisms(session, organism_dst=target, organism_src=target)


def test_organism_with_samples_cannot_be_deleted(session: SyncSession):
    user = create_user(session)
    create_sample(session, user, create_project(session, user), organism_name="Mouse")
    session.commit()
    session.delete(organism(session, "Mouse"))
    with pytest.raises(sa.exc.IntegrityError):
        session.flush()
    session.rollback()


def test_merging_projects_keeps_the_shared_organism(session: SyncSession):
    user = create_user(session)
    destination, source = create_project(session, user), create_project(session, user)
    kept = create_sample(session, user, destination, organism_name="Mouse")
    moved = create_sample(session, user, source, organism_name="Mouse")
    moved.name = kept.name
    session.commit()

    actions.merge_projects(session, project_dst=destination, project_src=source)
    session.commit()
    session.expire_all()
    assert session.get_one(Q.sample.select(id=kept.id)).organism.name == "Mouse"


def test_merging_projects_with_different_organisms_conflicts(session: SyncSession):
    user = create_user(session)
    destination, source = create_project(session, user), create_project(session, user)
    kept = create_sample(session, user, destination, organism_name="Human")
    moved = create_sample(session, user, source, organism_name="Mouse")
    moved.name = kept.name
    session.commit()

    with pytest.raises(ValueError, match="organism conflict"):
        actions.merge_projects(session, project_dst=destination, project_src=source)
    session.rollback()


def test_pandas_tables_show_the_organism_per_sample_only(session: SyncSession):
    """Rows of a sample carry its organism; library rows have none (a library has no organism of its own)."""
    user = create_user(session)
    project = create_project(session, user)
    seq_request = create_seq_request(session, user)
    library = create_library(session, user, seq_request)
    for name in ("Human", "Mouse"):
        actions.link_sample_library(session, create_sample(session, user, project, organism_name=name).id, library.id)
    session.commit()

    samples = session.get_pandas(Q.pd.seq_request_samples(seq_request.id), limit=None)
    assert sorted(samples["organism"]) == ["Human", "Mouse"]
    project_data = session.get_pandas(Q.pd.project_data(project.id), limit=None)
    assert sorted(project_data["organism"]) == ["Human", "Mouse"]

    libraries = session.get_pandas(Q.pd.seq_request_libraries(seq_request.id), limit=None)
    assert not {"organism", "genome_ref", "reference"} & set(libraries.columns)
