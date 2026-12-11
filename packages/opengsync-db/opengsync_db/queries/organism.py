from typing import Sequence

import sqlalchemy as sa

from ..models import Organism, OrganismAlias, Sample
from ..models.Organism import normalize_alias
from ..core import utils

normalize = normalize_alias


def create(
    name: str,
    scientific_name: str | None = None,
    tax_id: int | None = None,
    verified: bool = False,
    aliases: Sequence[str] = (),
) -> Organism:
    """A new organism with its name, scientific name and the given aliases as aliases (duplicate keys once)."""
    name = name.strip()
    scientific_name = scientific_name.strip() if scientific_name and scientific_name.strip() else None
    organism = Organism(name=name, scientific_name=scientific_name, tax_id=tax_id, verified=verified)
    seen: set[str] = set()
    for text in (name, scientific_name, *aliases):
        if text is None or not (key := normalize(text)) or key in seen:
            continue
        seen.add(key)
        organism.aliases.append(OrganismAlias(key=key, alias=text.strip()))
    return organism


def select(
    id: int | None = None,
    id_in: Sequence[int] | None = None,
    name: str | None = None,
    tax_id: int | None = None,
    verified: bool | None = None,
    statement: sa.Select[Organism] = sa.select(Organism),
) -> sa.Select[Organism]:
    if id is not None:
        statement = statement.where(Organism.id == id)
    if id_in is not None:
        statement = statement.where(Organism.id.in_(id_in))
    if name is not None:
        statement = statement.where(Organism.name == name)
    if tax_id is not None:
        statement = statement.where(Organism.tax_id == tax_id)
    if verified is not None:
        statement = statement.where(Organism.verified == verified)
    return statement


def search(
    word: str | None = None,
    statement: sa.Select[Organism] = sa.select(Organism),
) -> sa.Select[Organism]:
    """Organisms whose name or one of whose aliases matches the word: exact alias first, then by name similarity.
    Without a word, verified organisms first, by name."""
    if word is None or not (key := normalize(word)):
        return statement.order_by(Organism.verified.desc(), Organism.name)

    alias_match = sa.select(OrganismAlias.organism_id).where(OrganismAlias.key.contains(key, autoescape=True))
    exact_alias = sa.select(OrganismAlias.organism_id).where(OrganismAlias.key == key)
    return statement.where(
        sa.or_(Organism.id.in_(alias_match), utils.safe_trgm_search(Organism.name, word))
    ).order_by(
        Organism.id.in_(exact_alias).desc(),
        sa.func.similarity(Organism.name, word).desc(),
        Organism.verified.desc(),
        Organism.name,
    )


def select_alias(key: str | None = None, keys: Sequence[str] | None = None) -> sa.Select[OrganismAlias]:
    statement = sa.select(OrganismAlias)
    if key is not None:
        statement = statement.where(OrganismAlias.key == key)
    if keys is not None:
        statement = statement.where(OrganismAlias.key.in_(keys))
    return statement


def num_samples() -> sa.ScalarSelect[int]:
    """Correlated count of the organism's samples, for list pages."""
    return sa.select(sa.func.count(Sample.id)).where(Sample.organism_id == Organism.id).correlate(Organism).scalar_subquery()
