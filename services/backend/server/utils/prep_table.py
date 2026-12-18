"""Barcode cells of the lab prep table (``prep_table`` sheet).

The prep table has one row per library. A library with several index combinations
holds one value per combination in each barcode cell, separated by ``;``
(e.g. ``index_well = "A1;B1"``, ``name_i7 = "N701;N702"``).

A kit or name column with a single value applies to every combination, e.g. one kit for
all wells, or one name for the four sequences of a 10x set. Wells and sequences
identify one combination each, so they are given once per combination.
"""

import os
import re
from dataclasses import dataclass, field

import pandas as pd
from loguru import logger

from opengsync_db import models

from ..core import config
from . import barcodes

SEPARATOR = ";"

BARCODE_COLUMNS = ["index_well", "kit_i7", "name_i7", "sequence_i7", "kit_i5", "name_i5", "sequence_i5"]

# Columns whose single value applies to every combination of the library
BROADCAST_COLUMNS = {"kit_i7", "kit_i5", "name_i7", "name_i5"}

# Wells of 96- and 384-well plates, optionally zero-padded (A1, A01, P24), or the tube number
# some kits (e.g. NEB E7335) use as well
WELL_PATTERN = re.compile(r"^([A-P]0*([1-9]|1[0-9]|2[0-4])|[1-9][0-9]{0,2})$")


def read_prep_table(lab_prep: models.LabPrep) -> pd.DataFrame | None:
    """The rows with a library of the lab prep's uploaded prep table, or None without a prep file
    (``lab_prep.prep_file`` must be loaded)."""
    if lab_prep.prep_file is None:
        return None
    path = os.path.join(config.settings.app_config.media_folder, lab_prep.prep_file.path)
    if not os.path.exists(path):
        logger.warning(f"Lab prep file not found at {path}")
        return None

    prep_table = pd.read_excel(path, "prep_table")
    prep_table = prep_table.dropna(subset=["library_id", "library_name"])
    prep_table["library_id"] = prep_table["library_id"].astype(pd.Int64Dtype())
    return prep_table


def library_order(prep_table: pd.DataFrame) -> list[int]:
    """Library ids in the order the prep table lists them (first row of each library)."""
    return [int(library_id) for library_id in prep_table["library_id"].drop_duplicates().tolist()]


def order_differs(prep_order: list[int], library_ids: list[int]) -> bool:
    """Whether the prep table (``prep_order``, see :func:`library_order`) lists the libraries of a
    form in another order than the form does (``library_ids``). Only libraries in both count, so
    a prep table with other libraries, or missing some, is no reason to warn."""
    listed, in_prep = set(library_ids), set(prep_order)
    return [i for i in prep_order if i in listed] != [i for i in library_ids if i in in_prep]


def _clean_number_text(value: str) -> str:
    """Excel reads whole numbers as floats when the column has blanks: '12.0' -> '12'."""
    return re.sub(r"^(\d+)\.0$", r"\1", value)


def clean_kit_identifier(value: str) -> str | None:
    """Same as legacy ``CommonBarcodeInputForm.kit_identifier_clean_up``."""
    value = _clean_number_text(value.strip().removeprefix("#").strip())
    if not value:
        return None
    try:
        float(value)
        value = value.replace(",", ".")  # regional Excel may use a comma as decimal separator
    except ValueError:
        pass
    return value


def clean_well(value: str) -> str | None:
    """Upper-cased and without zero padding, as the barcode step matches kit wells: 'a01' -> 'A1'."""
    value = value.strip().upper()
    return re.sub(r"(?<=[A-Z])0+(?=\d)", "", value) or None


def clean_name(value: str) -> str | None:
    return _clean_number_text(value.strip()) or None


CLEANERS = {
    "index_well": clean_well,
    "kit_i7": clean_kit_identifier,
    "kit_i5": clean_kit_identifier,
    "name_i7": clean_name,
    "name_i5": clean_name,
    "sequence_i7": barcodes.clean_sequence,
    "sequence_i5": barcodes.clean_sequence,
}


@dataclass
class CellError:
    columns: list[str]
    message: str


@dataclass
class ParsedBarcodes:
    """The barcode cells of one prep table row, split into one value per combination."""
    values: dict[str, list[str | None]]
    num_combinations: int
    errors: list[CellError] = field(default_factory=list)

    def rows(self) -> list[dict[str, str | None]]:
        """One dict per combination; a column with a single value applies to every combination."""
        rows = []
        for i in range(self.num_combinations):
            row: dict[str, str | None] = {}
            for col, parts in self.values.items():
                if len(parts) == 1:
                    row[col] = parts[0]
                else:
                    row[col] = parts[i] if i < len(parts) else None
            if any(v is not None for v in row.values()):
                rows.append(row)
        return rows


def joined_names(library: models.Library, read: str) -> str:
    """The ``name_<read>`` cell for a library's stored indices, matching ``sequences_<read>_str(';')``.

    One name when all indices share it (e.g. the four sequences of a 10x set), else one per
    index. Empty when an index has no name, as a blank part would not be readable.
    """
    names = [
        getattr(index, f"name_{read}") for index in library.indices
        if getattr(index, f"sequence_{read}")
    ]
    if not names or any(not name for name in names):
        return ""
    if len(set(names)) == 1:
        return names[0]
    return SEPARATOR.join(names)


OTHER_SEPARATORS = re.compile(r"[\s,|/]")


def _has_other_separator(col: str, part: str) -> bool:
    """Whether a value looks like several values joined by something other than ';'."""
    if col.startswith("kit_"):
        part = part.removeprefix("#").strip()
        if re.fullmatch(r"\d+,\d+", part):
            return False  # a numeric kit identifier with a regional decimal comma, e.g. '1,5'
    return OTHER_SEPARATORS.search(part) is not None


def _split(value) -> list[str] | None:
    """The ';'-separated parts of a cell, a trailing ';' ignored. None for an empty cell."""
    if value is None or pd.isna(value):
        return None
    text = _clean_number_text(str(value).strip())
    if not text:
        return None
    parts = [part.strip() for part in text.split(SEPARATOR)]
    if len(parts) > 1 and parts[-1] == "":
        parts = parts[:-1]
    return parts


def parse_barcodes(row: pd.Series | dict) -> ParsedBarcodes:
    """Split and clean the barcode cells of a prep table row and check that they can be read.

    Only the format is checked: whether a kit, well or name exists is checked in the barcode step.
    """
    errors: list[CellError] = []
    values: dict[str, list[str | None]] = {}

    for col in BARCODE_COLUMNS:
        parts = _split(row.get(col))
        if parts is None:
            values[col] = []
            continue
        if any(part == "" for part in parts):
            errors.append(CellError([col], f"'{col}' has an empty value between '{SEPARATOR}'."))
        if other := [part for part in parts if _has_other_separator(col, part)]:
            errors.append(CellError(
                [col], f"'{col}' value '{other[0]}' contains a space or other separator. "
                f"Separate several values with semicolons '{SEPARATOR}', e.g. 'A1{SEPARATOR}B1'.",
            ))
            values[col] = []
            continue
        cleaned = [CLEANERS[col](part) if part else None for part in parts]
        values[col] = cleaned

        for raw, value in zip(parts, cleaned):
            if value is None:
                continue
            if col == "index_well" and not WELL_PATTERN.match(value):
                errors.append(CellError([col], f"Invalid index well '{raw}', must be a plate well like A1 or a tube number."))
            elif col.startswith("sequence_"):
                if (error := barcodes.check_sequence(value)) is not None:
                    errors.append(CellError([col], f"Invalid sequence '{raw}' in '{col}': {error}"))
                elif len(value) > getattr(models.LibraryIndex, col).type.length:
                    errors.append(CellError([col], f"Sequence '{raw}' in '{col}' is too long."))
            elif col.startswith("name_") and len(value) > getattr(models.LibraryIndex, col).type.length:
                errors.append(CellError([col], f"Name '{raw}' in '{col}' is too long."))

    counts = {col: len(parts) for col, parts in values.items() if parts}
    num_combinations = max(counts.values(), default=0)
    if num_combinations > 1:
        mismatched = [
            col for col, n in counts.items()
            if n != num_combinations and not (n == 1 and col in BROADCAST_COLUMNS)
        ]
        if mismatched:
            counted = ", ".join(f"'{col}': {n}" for col, n in counts.items())
            errors.append(CellError(
                list(counts.keys()),
                f"Barcode cells have different numbers of '{SEPARATOR}'-separated values ({counted}). "
                f"Give one value per index combination (a kit or name can be given once for all).",
            ))

    parsed = ParsedBarcodes(values=values, num_combinations=num_combinations, errors=errors)
    if not errors:
        parsed.errors.extend(_check_combinations(parsed.rows()))
    return parsed


def _check_combinations(rows: list[dict[str, str | None]]) -> list[CellError]:
    """Each combination must say how its i7 is found: a kit with a well or name, or a sequence."""
    for row in rows:
        has_i7 = row["sequence_i7"] is not None or row["kit_i7"] is not None or row["name_i7"] is not None
        if row["kit_i7"] is not None and row["index_well"] is None and row["name_i7"] is None:
            return [CellError(["kit_i7", "index_well", "name_i7"], "'index_well' or 'name_i7' must be given with 'kit_i7'.")]
        if row["name_i7"] is not None and row["kit_i7"] is None and row["sequence_i7"] is None:
            return [CellError(["name_i7", "kit_i7", "sequence_i7"], "'name_i7' needs 'kit_i7' or 'sequence_i7'.")]
        if not has_i7 and any(row[col] is not None for col in ("kit_i5", "name_i5", "sequence_i5")):
            return [CellError(["kit_i7", "name_i7", "sequence_i7"], "i5 is given without an i7 ('kit_i7' with 'index_well'/'name_i7', or 'sequence_i7').")]
    return []


# ``submission_layout`` sheet of the prep template: where each library of the prep was handed in.
# Its rows are in the order of the ``prep_table`` rows, so its plate and plate_well columns can be pasted there.

SUBMISSION_LAYOUT_SHEET = "submission_layout"
SUBMISSION_LAYOUT_COLUMNS = ["library_id", "library_name", "request", "submitted_as", "plate", "plate_well", "note"]


@dataclass
class SubmissionLayoutRow:
    library: models.Library
    submitted_as: str
    """'plate', 'tubes', or '' when the library has no position."""
    plate: str
    """Plates: the plate name, with the request in front when another request of the prep has a plate of that name
    (or the request alone for its unnamed default plate). Tubes: the tube set as entered."""
    plate_well: str
    """Well(s) or tube label(s) as entered, ';'-separated when the library's samples are in several."""
    note: str = ""
    """Why plate/plate_well cannot be pasted into the prep table as they are."""


def _natural_key(value: str) -> list:
    """'2' before '10', as the submission layout lists tubes."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", value)]


def submission_layout_rows(libraries: list[models.Library], direction: str = "rows") -> list[SubmissionLayoutRow]:
    """One row per library, in the order the prep table lists them: libraries handed in on plates first (by request,
    plate, then well across rows or down columns, as ``direction`` fills the template's plate_well), then in tubes
    (by request, set, label), then libraries without a position (by id).

    A library is placed by its own position (unpooled libraries), else by its samples' positions (rejected samples
    left out), else by its pool's. Needs each library's ``seq_request.submission_layout`` and samples loaded.
    """
    from opengsync_db import categories as C

    def well_key(well: str) -> tuple[int, int]:
        try:
            row, col = models.SampleSubmissionLayout.well_to_xy(well)
        except ValueError:
            return (99, 99)
        return (col, row) if direction == "columns" else (row, col)

    def sort_key(entry: models.SampleSubmissionLayout, layout_type) -> tuple:
        if layout_type == C.SubmissionLayoutType.PLATE:
            return (0, entry.seq_request_id, _natural_key(entry.set_name), well_key(entry.position))
        return (1, entry.seq_request_id, _natural_key(entry.set_name), _natural_key(entry.position))

    placements: list[tuple[models.Library, list[models.SampleSubmissionLayout]]] = []
    for library in libraries:
        entries = library.seq_request.submission_layout
        placed = [e for e in entries if e.library_id == library.id]
        if not placed:
            sample_ids = {
                link.sample_id for link in library.sample_links if link.sample.status != C.SampleStatus.REJECTED
            }
            placed = [e for e in entries if e.sample_id is not None and e.sample_id in sample_ids]
        if not placed and library.pool_id is not None:
            placed = [e for e in entries if e.pool_id == library.pool_id]
        placements.append((library, placed))

    # A plate keeps its name unless a plate of another request in the prep has the same one
    requests_by_plate: dict[str, set[int]] = {}
    for library, placed in placements:
        if library.seq_request.submission_layout_type == C.SubmissionLayoutType.PLATE:
            for e in placed:
                requests_by_plate.setdefault(e.set_name, set()).add(e.seq_request_id)

    def plate_name(entry: models.SampleSubmissionLayout, identifier: str) -> str:
        if not entry.set_name:
            return identifier  # the request's unnamed default plate
        if len(requests_by_plate[entry.set_name]) > 1:
            return f"{identifier}-{entry.set_name}"
        return entry.set_name

    keyed: list[tuple[tuple, SubmissionLayoutRow]] = []
    for library, placed in placements:
        seq_request = library.seq_request
        layout_type = seq_request.submission_layout_type
        if not placed or layout_type is None:
            keyed.append(((2, library.id), SubmissionLayoutRow(library, "", "", "")))
            continue

        placed.sort(key=lambda e: sort_key(e, layout_type))
        if layout_type == C.SubmissionLayoutType.PLATE:
            submitted_as = "plate"
            set_names = [plate_name(e, seq_request.identifier) for e in placed]
        else:
            submitted_as = "tubes"
            set_names = [e.set_name for e in placed]
        row = SubmissionLayoutRow(
            library, submitted_as,
            plate=SEPARATOR.join(dict.fromkeys(set_names)),
            plate_well=SEPARATOR.join(e.position for e in placed),
        )
        if submitted_as == "plate" and len(placed) > 1:
            row.note = "Samples in several wells: give the library one well."
        keyed.append((sort_key(placed[0], layout_type) + (library.id,), row))

    keyed.sort(key=lambda item: item[0])
    rows = [row for _, row in keyed]

    # Libraries of one sample (e.g. gene expression and antibody capture) share its well; the prep plate can hold only one
    wells: dict[tuple[str, str], list[SubmissionLayoutRow]] = {}
    for row in rows:
        if row.submitted_as == "plate" and not row.note:
            wells.setdefault((row.plate, row.plate_well), []).append(row)
    for shared in wells.values():
        if len(shared) > 1:
            for row in shared:
                row.note = "Well shared with another library of the prep: give each library its own well."
    return rows


def num_submission_plates(rows: list[SubmissionLayoutRow]) -> int:
    """Number of distinct plates the prep's libraries were handed in on."""
    return len({plate for row in rows if row.submitted_as == "plate" for plate in row.plate.split(SEPARATOR)})
