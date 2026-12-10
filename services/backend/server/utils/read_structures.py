"""Read structures in Picard/fgbio notation, one entry per read, separated by commas.

Each read is a series of ``<length><type>`` segments, e.g. ``151T,8B12M,8B,151T`` or
``6M4S91T,12B,12B,101S``. Types: T (template), B (sample barcode / index), M (molecular
barcode / UMI), S (skipped bases). This is the notation of the protocols' read structures.
"""
import re

import pandas as pd

from opengsync_db.core.read_structures import SEGMENT_TYPES, parse

_INVALID_SEGMENT = re.compile(rf"(?:[1-9]\d*[{SEGMENT_TYPES}])*(.*)")


def clean_read_structure(read_structure: str | None) -> str | None:
    """Upper-case and drop whitespace, e.g. ' 28t, 10b,10B , 90T ' -> '28T,10B,10B,90T'."""
    if read_structure is None or pd.isna(read_structure):
        return None
    read_structure = re.sub(r"\s+", "", str(read_structure)).upper()
    return read_structure or None


def check_read_structure(read_structure: str | None) -> str | None:
    """Spreadsheet ``validation_fnc``: error message if ``read_structure`` is not in read structure notation."""
    if read_structure is None or pd.isna(read_structure):
        return None
    for num, read in enumerate(str(read_structure).split(","), start=1):
        if not read:
            return f"Read {num} is empty. Separate reads with a single ',', e.g. '151T,8B,8B,151T'."
        if parse(read) is None:
            invalid = _INVALID_SEGMENT.fullmatch(read).group(1)  # type: ignore[union-attr]
            where = f" at '{invalid}'" if invalid != read else ""
            return (
                f"Invalid read {num} '{read}'{where}. Each read is a series of <length><type> segments "
                f"with type T (template), B (index), M (UMI) or S (skip), e.g. '151T,8B12M,8B,151T'."
            )
    return None
