"""Spreadsheet columns and checks for annotating samples: organisms and attributes.

Shared by the library annotation workflow and the sample links workflow.
"""
from typing import Sequence

import pandas as pd
from pydantic import BaseModel

from opengsync_db import models, categories as C, queries as Q, actions

from ...core import responses
from ...core.context import ctx
from ...utils import parsing
from ...components.inputs.spreadsheet import SpreadsheetInputField
from ...components.tables import TextColumn, QueryColumn, InvalidCellValue, MissingCellValue


# ── Organisms ──────────────────────────────────────────────────────────

def organism_names(ids: Sequence[int]) -> dict[int, str]:
    return {organism.id: organism.name for organism in ctx.session.get_all(Q.organism.select(id_in=ids), limit=None)}


def resolve_organisms(texts: Sequence[str]) -> dict[str, int]:
    """Pasted names, aliases (e.g. hg38) and tax ids of known organisms become their ids."""
    return actions.resolve_organisms(ctx.session, texts)


def organism_column() -> QueryColumn:
    """A known organism (names and aliases resolve to it), or the name of a new one, created unverified on completion."""
    return QueryColumn(
        "organism_id", "Organism", 300, required=True, url=lambda: responses.url_for("query_organisms"),
        lookup=organism_names, resolve=resolve_organisms, allow_new=True,
        name_column=TextColumn(
            "organism_name", "Organism", 300, required=True, max_length=models.Organism.MAX_NAME_LENGTH, min_length=2,
        ),
    )


def check_new_organisms(spreadsheet: SpreadsheetInputField, df: pd.DataFrame) -> None:
    """A new organism needs a name: words like "unknown" or "other" are not one."""
    class RowSchema(BaseModel):
        organism_id: int | None
        organism_name: str | None = None

    for idx, row in parsing.safe_iter(df, RowSchema):
        if row.organism_id is None and row.organism_name is not None:
            key = Q.organism.normalize(row.organism_name)
            if not key or key in models.Organism.NOT_AN_ORGANISM:
                spreadsheet.add_error(idx, "organism_id", InvalidCellValue(
                    f"'{row.organism_name}' is not an organism. Please name the organism, e.g. 'Human' or "
                    "'Metagenome' for microbial communities, or contact us if you are unsure."
                ))


# ── Attributes ─────────────────────────────────────────────────────────

_SEX_VALUES = {"f": "female", "female": "female", "w": "female", "m": "male", "male": "male"}


def normalize_sex(value):
    """One spelling per value for downstream analysis ('F', 'f', 'Female' -> 'female'); others kept as given."""
    if pd.isna(value):
        return value
    return _SEX_VALUES.get(str(value).strip().lower(), value)


def attribute_column(label: str) -> TextColumn:
    return TextColumn(label, label.replace("_", " ").title(), 100, max_length=models.SampleAttribute.MAX_NAME_LENGTH)


def predefined_attribute_columns() -> list[TextColumn]:
    """A column per predefined attribute type (sex, age, tissue, ...)."""
    return [attribute_column(t.label) for t in C.AttributeType.as_list()[1:]]


def check_attribute_column_names(spreadsheet: SpreadsheetInputField, df: pd.DataFrame) -> bool:
    """False (with an error) when a column name is too short to describe an attribute."""
    if df.columns.str.len().min() < 3:
        shortest_col = df.columns[df.columns.str.len() == df.columns.str.len().min()].values[0]
        spreadsheet.add_general_error(f"Column: '{shortest_col}', specify more descriptive column name by right-clicking column and 'Rename this column'",)
        return False
    return True


def add_attribute_columns(spreadsheet: SpreadsheetInputField, df: pd.DataFrame, sample_columns: Sequence[str]) -> None:
    """Columns added in the editor (custom attributes) get a definition, so they render again with errors."""
    for col in df.columns:
        if col not in spreadsheet.columns.keys() and col not in sample_columns:
            spreadsheet.add_column(attribute_column(col))


def check_attributes_filled(spreadsheet: SpreadsheetInputField, df: pd.DataFrame, sample_columns: Sequence[str]) -> None:
    """A used attribute column must be filled for every sample."""
    for idx, row in df.iterrows():
        for col in df.columns:
            if col in sample_columns:
                continue

            if pd.isna(df[col]).all():
                continue

            if pd.isna(row[col]):
                column = spreadsheet.columns[col].name if col in spreadsheet.columns else col
                spreadsheet.add_error(idx, col, MissingCellValue(
                    f"Missing value for '{column}': a column must be filled for every sample or left empty (use 'NA' if not applicable)."
                ))


def clean_attributes(df: pd.DataFrame) -> pd.DataFrame:
    """Drop empty rows and spell sex values one way."""
    df = df.dropna(how="all")
    for col in df.columns:
        if col.lower() == "sex":
            df[col] = df[col].map(normalize_sex)
    return df


def set_sample_attributes(sample: models.Sample, values: dict[str, object]) -> None:
    """Set the attributes of ``values`` (``_attr_<label>`` -> value) on a sample: predefined types by label, others custom."""
    predefined = {attr.label: attr for attr in C.AttributeType.as_list()}
    for key, value in values.items():
        if not key.startswith("_attr_") or pd.isna(value):  # type: ignore[arg-type]
            continue
        label = key.removeprefix("_attr_")
        sample.set_attribute(key=label, type=predefined.get(label, C.AttributeType.CUSTOM), value=str(value))
