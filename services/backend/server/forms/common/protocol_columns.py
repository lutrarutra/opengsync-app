"""Spreadsheet QueryColumn selecting protocols by id, searched by name (core/query_options.py)."""
import json
from typing import Sequence

import pandas as pd
import sqlalchemy as sa

from opengsync_db import models, queries as Q, categories as C

from ...components.inputs.spreadsheet import SpreadsheetInputField
from ...components.tables.spreadsheet import QueryColumn, TextColumn, MissingCellValue
from ...core import responses
from ...utils import read_structures
from ...core.context import ctx


def _names(ids: Sequence[int]) -> dict[int, str]:
    stmt = Q.protocol.select().where(models.Protocol.id.in_(ids))
    return {protocol.id: protocol.name for protocol in ctx.session.get_all(stmt, limit=None)}


def _resolve(texts: Sequence[str]) -> dict[str, int]:
    """Texts naming exactly one protocol (ignoring case)."""
    keys = {text: text.strip().lower() for text in texts}
    stmt = Q.protocol.select().where(sa.func.lower(models.Protocol.name).in_(sorted(set(keys.values()))))
    matches: dict[str, set[int]] = {}
    for protocol in ctx.session.get_all(stmt, limit=None):
        matches.setdefault(protocol.name.lower(), set()).add(protocol.id)
    return {text: next(iter(matches[key])) for text, key in keys.items() if len(matches.get(key, ())) == 1}


def protocol_column(label: str, name: str, width: float, required: bool = False, read_only: bool = False) -> QueryColumn:
    return QueryColumn(
        label, name, width, required=required, read_only=read_only,
        url=lambda: responses.url_for("query_protocols"), lookup=_names, resolve=_resolve,
    )


READ_STRUCTURE_REQUIRED = "Read structure is required when the protocol is unknown or has no read structure."


def read_structure_column(label: str = "read_structure", name: str = "Read Structure", width: float = 300) -> TextColumn:
    """The library's own read structure (Picard notation, e.g. '151T,8B,8B,151T'); left empty, the protocol's is used."""
    return TextColumn(
        label, name, width, max_length=models.Library._read_structure.type.length,  # type: ignore[attr-defined]
        clean_up_fnc=read_structures.clean_read_structure, validation_fnc=read_structures.check_read_structure,
    )


def check_read_structures(
    spreadsheet: SpreadsheetInputField, df: pd.DataFrame,
    protocol_col: str = "protocol_id", read_structure_col: str = "read_structure",
) -> None:
    """Flags rows without a read structure whose protocol is unknown (empty) or has none."""
    # Optional columns may be left out of a submission
    protocols = df[protocol_col] if protocol_col in df.columns else pd.Series(None, index=df.index, dtype=object)
    read_structures = df[read_structure_col] if read_structure_col in df.columns else pd.Series(None, index=df.index, dtype=object)

    protocol_ids = sorted({int(protocol_id) for protocol_id in protocols.dropna()})
    protocol_read_structures: dict[int, str | None] = dict(ctx.session.execute(
        sa.select(models.Protocol.id, models.Protocol.read_structure).where(models.Protocol.id.in_(protocol_ids))
    ).all()) if protocol_ids else {}  # type: ignore[arg-type]

    for idx in df.index:
        value = read_structures.at[idx]
        if pd.notna(value) and str(value).strip():
            continue
        protocol_id = protocols.at[idx]
        if pd.isna(protocol_id) or protocol_read_structures.get(int(protocol_id)) is None:
            spreadsheet.add_error(idx, read_structure_col, MissingCellValue(READ_STRUCTURE_REQUIRED))


def suggest_by_service_type(column: QueryColumn, key_label: str, service_types: dict[str, C.ServiceType]) -> None:
    """The protocols of a row's service type are listed first, until something is typed (which searches all).

    ``service_types``: the row's value in ``key_label`` (as its cell holds it) -> the library's service type.
    Custom libraries get all protocols.
    """
    column.set_suggestions(key_label, {
        key: ({"service_type_in": json.dumps([service_type.id])}, f"{service_type.label} protocols")
        for key, service_type in service_types.items() if service_type != C.ServiceType.CUSTOM
    })
