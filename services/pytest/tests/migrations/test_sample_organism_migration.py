"""Sample organism migration (d4e7a2c9b815): library.genome_ref_id becomes sample.organism_id.

The database is cloned from the test template (current models). To get the state before the migration, the organism
tables and sample.organism_id are dropped and library.genome_ref_id is added back; then the previous revision is
stamped and the migration must recreate what the models define and move every sample to its libraries' organism.
"""
import pytest
import sqlalchemy as sa
from alembic import command

from opengsync_db import SyncSession, actions

from ..db.create_units import create_user, create_project, create_seq_request, create_sample, create_library
from .test_checklist_log_migration import engine  # noqa: F401 (fixture)
from .test_status_history_migration import _config

REVISION = "d4e7a2c9b815"
PREVIOUS = "b3f8a1d6c540"

# GenomeRef ids before the migration
CUSTOM, HUMAN, MOUSE, ECOLI, COVID = 0, 1, 2, 4, 6


def _schema(connection: sa.Connection) -> dict:
    inspector = sa.inspect(connection)

    def columns(table: str) -> set:
        return {(c["name"], str(c["type"]), c["nullable"]) for c in inspector.get_columns(table)}

    def indexes(table: str) -> set:
        return {(i["name"], tuple(i["column_names"]), bool(i["unique"])) for i in inspector.get_indexes(table)}

    def foreign_keys(table: str) -> set:
        return {
            (fk["name"], tuple(fk["constrained_columns"]), fk["referred_table"], fk["options"].get("ondelete"))
            for fk in inspector.get_foreign_keys(table)
        }

    return {
        "organism_columns": columns("organism"),
        "organism_unique": {(uc["name"], tuple(uc["column_names"])) for uc in inspector.get_unique_constraints("organism")},
        "organism_indexes": indexes("organism"),
        "alias_columns": columns("organism_alias"),
        "alias_pk": tuple(inspector.get_pk_constraint("organism_alias")["constrained_columns"]),
        "alias_indexes": indexes("organism_alias"),
        "alias_foreign_keys": foreign_keys("organism_alias"),
        "sample_columns": columns("sample"),
        "sample_indexes": indexes("sample"),
        "sample_foreign_keys": foreign_keys("sample"),
        "library_columns": columns("library"),
    }


def _to_previous_schema(conn: sa.Connection, genome_refs: dict[int, int] | None = None) -> None:
    """Undo the migration's schema by hand; ``genome_refs`` maps library id -> GenomeRef id (default CUSTOM)."""
    conn.execute(sa.text("ALTER TABLE library ADD COLUMN genome_ref_id smallint NOT NULL DEFAULT 0"))
    for library_id, genome_ref_id in (genome_refs or {}).items():
        conn.execute(sa.text("UPDATE library SET genome_ref_id = :g WHERE id = :id"), {"g": genome_ref_id, "id": library_id})
    conn.execute(sa.text("ALTER TABLE library ALTER COLUMN genome_ref_id DROP DEFAULT"))
    conn.execute(sa.text("ALTER TABLE sample DROP COLUMN organism_id"))
    conn.execute(sa.text("DROP TABLE organism_alias"))
    conn.execute(sa.text("DROP TABLE organism"))


def test_migration_matches_models(engine: sa.Engine):  # noqa: F811
    with engine.connect() as conn:
        expected = _schema(conn)
        _to_previous_schema(conn)
        conn.commit()
        command.stamp(_config(conn), PREVIOUS)
        conn.commit()

        command.upgrade(_config(conn), REVISION)
        conn.commit()
        assert _schema(conn) == expected

        command.downgrade(_config(conn), PREVIOUS)
        conn.commit()
        inspector = sa.inspect(conn)
        assert not inspector.has_table("organism") and not inspector.has_table("organism_alias")
        assert "organism_id" not in {c["name"] for c in inspector.get_columns("sample")}
        assert "genome_ref_id" in {c["name"] for c in inspector.get_columns("library")}


def test_migration_moves_genome_refs_to_sample_organisms(session: SyncSession):
    user = create_user(session)
    project = create_project(session, user)
    seq_request = create_seq_request(session, user)
    samples = {name: create_sample(session, user, project) for name in ("human", "mouse", "covid", "ecoli", "custom", "no_libraries", "pool_a", "pool_b")}
    genome_refs = {"human": HUMAN, "mouse": MOUSE, "covid": COVID, "ecoli": ECOLI, "custom": CUSTOM}
    library_genome_refs: dict[int, int] = {}
    for name, genome_ref_id in genome_refs.items():
        # two libraries per sample, of the same genome
        for _ in range(2):
            library = create_library(session, user, seq_request)
            actions.link_sample_library(session, samples[name].id, library.id)
            library_genome_refs[library.id] = genome_ref_id
    # a multiplexed library of two samples
    pooled = create_library(session, user, seq_request)
    for name in ("pool_a", "pool_b"):
        actions.link_sample_library(session, samples[name].id, pooled.id)
    library_genome_refs[pooled.id] = MOUSE
    session.commit()
    sample_ids = {name: sample.id for name, sample in samples.items()}

    with session.get_bind().connect() as conn:
        _to_previous_schema(conn, library_genome_refs)
        conn.commit()
        command.stamp(_config(conn), PREVIOUS)
        conn.commit()

        command.upgrade(_config(conn), REVISION)
        conn.commit()

        organisms = dict(conn.execute(sa.text(
            "SELECT s.id, o.name FROM sample s JOIN organism o ON o.id = s.organism_id WHERE s.id = ANY(:ids)"
        ), {"ids": list(sample_ids.values())}).tuples().all())
        resolved = dict(conn.execute(sa.text(
            "SELECT a.key, o.name FROM organism_alias a JOIN organism o ON o.id = a.organism_id WHERE a.key = ANY(:keys)"
        ), {"keys": ["hg38", "homosapiens", "mm10", "covid", "ecoli", "metatranscriptome", "unknown"]}).tuples().all())
        custom = conn.execute(sa.text("SELECT count(*) FROM organism WHERE name = 'Custom'")).scalar_one()
        null_organisms = conn.execute(sa.text("SELECT count(*) FROM sample WHERE organism_id IS NULL")).scalar_one()

        command.downgrade(_config(conn), PREVIOUS)
        conn.commit()
        downgraded = dict(conn.execute(sa.text(
            "SELECT id, genome_ref_id FROM library WHERE id = ANY(:ids)"
        ), {"ids": list(library_genome_refs)}).tuples().all())

    assert {name: organisms[sample_id] for name, sample_id in sample_ids.items()} == {
        # the old CUSTOM genome (and samples without libraries) become Metagenome, which also covers metatranscriptomes
        "human": "Human", "mouse": "Mouse", "covid": "SARS-CoV-2", "ecoli": "E. coli", "custom": "Metagenome",
        "no_libraries": "Metagenome", "pool_a": "Mouse", "pool_b": "Mouse",
    }
    assert null_organisms == 0
    # no placeholder organism: "unknown" is not an alias, customers name the organism
    assert custom == 0
    assert resolved == {
        "hg38": "Human", "homosapiens": "Human", "mm10": "Mouse", "covid": "SARS-CoV-2", "ecoli": "E. coli",
        "metatranscriptome": "Metagenome",
    }
    # the downgrade gives every library its samples' organism back as a genome ref
    assert downgraded == library_genome_refs


def test_migration_aborts_for_samples_with_different_genome_refs(session: SyncSession):
    user = create_user(session)
    seq_request = create_seq_request(session, user)
    sample = create_sample(session, user, create_project(session, user))
    library_genome_refs = {}
    for genome_ref_id in (HUMAN, MOUSE):
        library = create_library(session, user, seq_request)
        actions.link_sample_library(session, sample.id, library.id)
        library_genome_refs[library.id] = genome_ref_id
    session.commit()

    with session.get_bind().connect() as conn:
        _to_previous_schema(conn, library_genome_refs)
        conn.commit()
        command.stamp(_config(conn), PREVIOUS)
        conn.commit()

        with pytest.raises(RuntimeError, match=str(sample.id)):
            command.upgrade(_config(conn), REVISION)
