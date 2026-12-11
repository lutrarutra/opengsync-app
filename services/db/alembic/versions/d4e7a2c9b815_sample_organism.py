"""sample organism: library.genome_ref (fixed enum) becomes sample.organism_id (organism table with aliases)

Revision ID: d4e7a2c9b815
Revises: b3f8a1d6c540
Create Date: 2026-12-10 18:00:00.000000

The organism lives on the sample: every sample takes the genome_ref of its libraries (they never disagree, the
upgrade aborts if they do). Organisms are rows that grow from submissions, aliases (human, hg38, Homo sapiens, ...)
resolve to one organism, mixed organisms (e.g. Human-Mouse) are rows of their own and tax ids are optional.
Samples of the old CUSTOM genome go to "Metagenome" (NCBI 256318, which also covers metatranscriptomes): most of
them are microbial community samples whose species nobody named. A one-off script moves the rest to their organism.
"""
from typing import Sequence, Union
import re

import sqlalchemy as sa
from alembic import op


revision: str = "d4e7a2c9b815"
down_revision: Union[str, Sequence[str], None] = "b3f8a1d6c540"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# name, scientific name, tax id, aliases; frozen here (the app's normalization may change later)
SEED: list[tuple[str, str | None, int | None, list[str]]] = [
    ("Human", "Homo sapiens", 9606, ["H. sapiens", "hs", "hsa", "hg19", "hg38", "GRCh37", "GRCh38"]),
    ("Mouse", "Mus musculus", 10090, ["M. musculus", "mm", "mmu", "mm10", "mm39", "GRCm38", "GRCm39"]),
    ("SARS-CoV-2", None, 2697049, ["Covid", "COVID-19"]),
    ("E. coli", "Escherichia coli", 562, []),
    ("Yeast", "Saccharomyces cerevisiae", 4932, ["S. cerevisiae", "sacCer3", "R64"]),
    ("Pig", "Sus scrofa", 9823, ["porcine", "swine", "Sscrofa11"]),
    ("Rat", "Rattus norvegicus", 10116, ["rn6", "rn7", "mRatBN7"]),
    ("Xenopus laevis", None, 8355, ["Xenopus", "African clawed frog"]),
    ("HPV", "Human papillomavirus", 10566, []),
    ("Chlamydia", None, 810, []),
    ("Metagenome", None, 256318, ["metagenomic", "microbiome", "metatranscriptome", "metatranscriptomic"]),
]
# Organism of the samples of the old CUSTOM genome (0) and of samples without libraries
FALLBACK_TAX_ID = 256318

# old GenomeRef id -> tax id (0 = CUSTOM has none)
GENOME_REF_TAX_IDS = {1: 9606, 2: 10090, 3: 4932, 4: 562, 5: 9823, 6: 2697049}


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def upgrade() -> None:
    organism = op.create_table(
        "organism",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("scientific_name", sa.String(length=128), nullable=True),
        sa.Column("tax_id", sa.Integer(), nullable=True),
        sa.Column("verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("name", name="organism_name_key"),
        sa.UniqueConstraint("scientific_name", name="organism_scientific_name_key"),
        sa.UniqueConstraint("tax_id", name="organism_tax_id_key"),
    )
    op.create_index(
        "trgm_organism_name_idx", "organism", [sa.text("lower(name) gin_trgm_ops")], postgresql_using="gin",
    )
    alias = op.create_table(
        "organism_alias",
        sa.Column("key", sa.String(length=128), primary_key=True),
        sa.Column("alias", sa.String(length=128), nullable=False),
        sa.Column("organism_id", sa.Integer(), sa.ForeignKey("organism.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_organism_alias_organism_id", "organism_alias", ["organism_id"])

    organism_rows, alias_rows = [], []
    for organism_id, (name, scientific_name, tax_id, aliases) in enumerate(SEED, start=1):
        organism_rows.append(dict(id=organism_id, name=name, scientific_name=scientific_name, tax_id=tax_id, verified=True))
        seen: set[str] = set()
        for text in [name, scientific_name, *aliases]:
            if text is None or (key := _key(text)) in seen:
                continue
            seen.add(key)
            alias_rows.append(dict(key=key, alias=text, organism_id=organism_id))
    op.bulk_insert(organism, organism_rows)
    op.bulk_insert(alias, alias_rows)
    op.execute(sa.text("SELECT setval(pg_get_serial_sequence('organism', 'id'), (SELECT max(id) FROM organism))"))

    op.add_column("sample", sa.Column("organism_id", sa.Integer(), nullable=True))
    op.create_foreign_key("sample_organism_id_fkey", "sample", "organism", ["organism_id"], ["id"], ondelete="RESTRICT")
    op.create_index("ix_sample_organism_id", "sample", ["organism_id"])

    conflicts = op.get_bind().execute(sa.text("""
        SELECT l.sample_id FROM sample_library_link l JOIN library lib ON lib.id = l.library_id
        GROUP BY l.sample_id HAVING count(DISTINCT lib.genome_ref_id) > 1
    """)).scalars().all()
    if conflicts:
        raise RuntimeError(f"Samples with libraries of different genome references, cannot pick one organism: {sorted(conflicts)}")

    tax_id_case = " ".join(f"WHEN {genome_ref_id} THEN {tax_id}" for genome_ref_id, tax_id in GENOME_REF_TAX_IDS.items())
    op.execute(sa.text(f"""
        UPDATE sample s SET organism_id = o.id
        FROM (
            SELECT DISTINCT l.sample_id, lib.genome_ref_id
            FROM sample_library_link l JOIN library lib ON lib.id = l.library_id
        ) x
        JOIN organism o ON o.tax_id = CASE x.genome_ref_id {tax_id_case} END
        WHERE s.id = x.sample_id
    """))
    # CUSTOM, and samples without libraries
    op.execute(sa.text(f"UPDATE sample SET organism_id = (SELECT id FROM organism WHERE tax_id = {FALLBACK_TAX_ID}) WHERE organism_id IS NULL"))
    op.alter_column("sample", "organism_id", nullable=False)

    op.drop_column("library", "genome_ref_id")


def downgrade() -> None:
    op.add_column("library", sa.Column("genome_ref_id", sa.SmallInteger(), nullable=False, server_default="0"))
    genome_ref_case = " ".join(f"WHEN {tax_id} THEN {genome_ref_id}" for genome_ref_id, tax_id in GENOME_REF_TAX_IDS.items())
    # A library takes its samples' organism if they all agree on one that had a GenomeRef, else CUSTOM (0)
    op.execute(sa.text(f"""
        UPDATE library lib SET genome_ref_id = x.genome_ref_id
        FROM (
            SELECT l.library_id, min(CASE o.tax_id {genome_ref_case} ELSE 0 END) AS genome_ref_id
            FROM sample_library_link l
            JOIN sample s ON s.id = l.sample_id
            JOIN organism o ON o.id = s.organism_id
            GROUP BY l.library_id
            HAVING count(DISTINCT o.id) = 1
        ) x
        WHERE lib.id = x.library_id
    """))
    op.alter_column("library", "genome_ref_id", server_default=None)

    op.drop_index("ix_sample_organism_id", table_name="sample")
    op.drop_constraint("sample_organism_id_fkey", "sample", type_="foreignkey")
    op.drop_column("sample", "organism_id")
    op.drop_index("ix_organism_alias_organism_id", table_name="organism_alias")
    op.drop_table("organism_alias")
    op.drop_index("trgm_organism_name_idx", table_name="organism")
    op.drop_table("organism")
