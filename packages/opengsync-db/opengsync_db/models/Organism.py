import re
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .Base import Base

if TYPE_CHECKING:
    from .Sample import Sample


_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_alias(text: str) -> str:
    """The lookup key of an organism name or alias: lowercase letters and digits only, so 'Homo_sapiens',
    'H. sapiens' and 'homo sapiens ' are one key. Same convention as the compact trigram indexes."""
    return _NON_ALNUM.sub("", text.lower())


class Organism(Base):
    """The organism a sample is analysed against. Grows from submissions: unknown names create unverified
    organisms that staff verify or merge into another one. Mixed organisms (e.g. 'Human-Mouse') are rows
    of their own without a tax id."""
    __tablename__ = "organism"

    MAX_NAME_LENGTH = 128
    # Normalized words that say the organism is not known: never an organism, a submission must name one
    NOT_AN_ORGANISM = frozenset({
        "unknown", "other", "custom", "none", "na", "nan", "null", "undefined", "notspecified", "unspecified",
        "notapplicable", "tbd", "various",
    })

    id: Mapped[int] = mapped_column(sa.Integer, default=None, primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(MAX_NAME_LENGTH), nullable=False, unique=True)
    scientific_name: Mapped[str | None] = mapped_column(sa.String(MAX_NAME_LENGTH), nullable=True, unique=True, default=None)
    tax_id: Mapped[int | None] = mapped_column(sa.Integer, nullable=True, unique=True, default=None)
    verified: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())

    aliases: Mapped[list["OrganismAlias"]] = relationship(
        "OrganismAlias", back_populates="organism", lazy="select",
        cascade="save-update, merge, delete, delete-orphan", order_by="OrganismAlias.alias",
    )
    # passive_deletes="all": deleting an organism never touches its samples, the RESTRICT foreign key refuses it
    samples: Mapped[list["Sample"]] = relationship("Sample", back_populates="organism", lazy="select", passive_deletes="all")

    # Loaded with orm.with_expression(Organism._num_samples, Q.organism.num_samples()) on list pages
    _num_samples: Mapped[int | None] = orm.query_expression()

    @property
    def num_samples(self) -> int:
        return self._num_samples if self._num_samples is not None else len(self.samples)

    @property
    def display_name(self) -> str:
        if self.scientific_name and self.scientific_name != self.name:
            return f"{self.name} ({self.scientific_name})"
        return self.name

    def search_value(self) -> int:
        return self.id

    def search_name(self) -> str:
        return self.display_name

    def __str__(self) -> str:
        return f"Organism('{self.name}', tax_id={self.tax_id}, verified={self.verified})"

    def __repr__(self) -> str:
        return self.__str__()

    __table_args__ = (
        sa.Index(
            "trgm_organism_name_idx",
            sa.text("lower(name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
    )


class OrganismAlias(Base):
    """A name that resolves to one organism. `key` is the normalized text, so an alias can only point to one
    organism. The organism's own name and scientific name are stored as aliases too."""
    __tablename__ = "organism_alias"

    key: Mapped[str] = mapped_column(sa.String(Organism.MAX_NAME_LENGTH), primary_key=True)
    alias: Mapped[str] = mapped_column(sa.String(Organism.MAX_NAME_LENGTH), nullable=False)
    organism_id: Mapped[int] = mapped_column(sa.ForeignKey("organism.id", ondelete="CASCADE"), nullable=False, index=True)
    organism: Mapped[Organism] = relationship(Organism, back_populates="aliases", lazy="select")

    def __str__(self) -> str:
        return f"OrganismAlias('{self.alias}' -> {self.organism_id})"

    def __repr__(self) -> str:
        return self.__str__()
