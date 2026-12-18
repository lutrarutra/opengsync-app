from typing import Any, TypeVar, Sequence

import pandas as pd
import sqlalchemy as sa
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy import sql

from ..models.Base import Base
from .EnumColumn import EnumColumn

SAModelType = TypeVar("SAModelType", bound=Base)
ScalarType = TypeVar("ScalarType")
QueryOptions = sa.sql.base.ExecutableOption | Sequence[sa.sql.base.ExecutableOption] | None
ColumnOptions = sa.ColumnElement[Any] | InstrumentedAttribute[Any] | sa.Function[Any]
type OrderBy = sql.expression.UnaryExpression


def prepare_pandas_statement(statement: sa.Select) -> tuple[sa.Select, list[sa.ColumnElement[Any]]]:
    """Label mapped columns with their Python keys before reading into pandas.

    Columns are taken from the ORM-level `column_descriptions` rather than `selected_columns`:
    the latter strips ORM annotations, which drops implicit joins such as joined-table
    inheritance (`IndexKit` -> `kit JOIN index_kit`) and leaves a cartesian product.
    """
    expressions: list[Any] = []
    for description in statement.column_descriptions:
        expr = description["expr"]
        entity = description["entity"]
        if entity is not None and expr is entity:
            expressions.extend(getattr(entity, attr.key) for attr in sa.inspect(entity).mapper.column_attrs)
        else:
            expressions.append(expr)

    selected_columns: list[sa.ColumnElement[Any]] = []
    for expr in expressions:
        column = expr.__clause_element__() if hasattr(expr, "__clause_element__") else expr
        key = getattr(column, "key", None)
        name = getattr(column, "name", None)
        selected_columns.append(
            column.label(key) if key is not None and key != name else column
        )
    return (
        statement.with_only_columns(*selected_columns),
        selected_columns,
    )


def map_pandas_enum_columns(dataframe: Any, columns: list[sa.ColumnElement[Any]]) -> Any:
    """Apply EnumColumn result conversion to DataFrame columns."""
    for column in columns:
        if isinstance(column.type, EnumColumn):
            name = getattr(column, "name", None)
            if name is not None and name in dataframe:
                enum_class = column.type.enum_class
                # lenient like EnumColumn.process_result_value: unknown ids give placeholders
                dataframe[name] = pd.Series(
                    [enum_class.from_db(val) if pd.notna(val) else None for val in dataframe[name]],
                    index=dataframe.index, dtype="object",
                )
    return dataframe


def escape_like(value: str) -> str:
    """Escape LIKE/ILIKE wildcards so `value` matches literally (use with escape="\\")."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def safe_ilike(
    column: sql.ColumnElement | InstrumentedAttribute, value: str,
) -> sql.ColumnElement[bool]:
    """ILIKE with SQL wildcard characters escaped (exact substring match)."""
    return column.ilike(f"%{escape_like(value)}%", escape="\\")


def compact_key(column: sql.ColumnElement | InstrumentedAttribute) -> sql.ColumnElement[str]:
    """Lowercase with everything except [a-z0-9] removed: "scRNA_seq-01" and "scrnaseq01" compare equal.

    The "trgm_*_compact_idx" indexes are built on exactly
    `regexp_replace(lower(<column>), '[^a-z0-9]+', '', 'g')`; keep them in sync. The constants are
    inlined rather than bound so Postgres can match the expression to the index under generic plans.
    """
    return sa.func.regexp_replace(
        sa.func.lower(column),
        sa.literal_column("'[^a-z0-9]+'"),
        sa.literal_column("''"),
        sa.literal_column("'g'"),
    )


def norm_text(column: sql.ColumnElement | InstrumentedAttribute) -> sql.ColumnElement[str]:
    """Trimmed, lowercased, whitespace runs collapsed: "Medical  University " and "medical university" compare equal.

    Same key as `norm_text_py`.
    """
    return sa.func.lower(sa.func.trim(sa.func.regexp_replace(
        column,
        sa.literal_column(r"'\s+'"),
        sa.literal_column("' '"),
        sa.literal_column("'g'"),
    )))


def norm_text_py(value: str) -> str:
    """Python counterpart of `norm_text`."""
    return " ".join(value.split()).lower()


def norm_email(email: str) -> str:
    """Strips whitespace and lowercases the domain; the local part keeps the case as entered."""
    local, sep, domain = email.strip().rpartition("@")
    if not sep:
        return domain
    return f"{local}@{domain.lower()}"


def safe_trgm_search(
    column: sql.ColumnElement | InstrumentedAttribute, value: str, threshold: float = 0.05,
) -> sql.ColumnElement[bool]:
    """Trigram similarity search allowing typos.
    
    Uses pg_trgm similarity() with a configurable threshold.
    Default threshold of 0.05 allows moderate typos while avoiding noise.
    """
    return sa.func.similarity(column, value) > threshold


def apply_settings(
    statement: sa.Select[SAModelType],
    order_by: OrderBy | None = None,
    limit: int | None = None,
    options: QueryOptions | None = None,
    offset: int | None = None
) -> sa.Select[Any]:
    if order_by is not None:
        statement = statement.order_by(sa.nulls_last(order_by))
    if offset is not None:
        statement = statement.offset(offset)
    if limit is not None:
        statement = statement.limit(limit)
    if options is not None:
        statement = statement.options(options) if isinstance(options, sa.sql.base.ExecutableOption) else statement.options(*options)
    return statement