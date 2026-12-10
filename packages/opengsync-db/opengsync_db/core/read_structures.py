"""Read structures in Picard/fgbio notation, one entry per read, separated by commas.

Each read is a series of ``<length><type>`` segments, e.g. ``151T,8B12M,8B,151T`` or
``6M4S91T,12B,12B,101S``. Types: T (template), B (sample barcode / index), M (molecular
barcode / UMI), S (skipped bases).
"""
import re

SEGMENT_TYPES = "TBMS"
SEQUENCING_READS = ("r1", "i1", "i2", "r2")

_SEGMENT = re.compile(rf"([1-9]\d*)([{SEGMENT_TYPES}])")
_READ = re.compile(rf"(?:[1-9]\d*[{SEGMENT_TYPES}])+")


def parse(read_structure: str) -> list[list[tuple[int, str]]] | None:
    """The ``(length, type)`` segments of each read, or None if not in read structure notation."""
    reads = []
    for read in read_structure.split(","):
        if not _READ.fullmatch(read):
            return None
        reads.append([(int(length), segment_type) for length, segment_type in _SEGMENT.findall(read)])
    return reads


def cycles_per_read(read_structure: str) -> dict[str, int] | None:
    """Cycles of each sequencing read, keyed 'r1', 'i1', 'i2', 'r2' (reads not in the structure are left out).

    Index reads (I1, I2 in order) have a barcode (B) and no template (T) segment, e.g. '8B12M';
    all others are R1 and R2 in order, including fully skipped ones ('101S'),
    e.g. '6M4S91T,12B,12B,101S' -> {'r1': 101, 'i1': 12, 'i2': 12, 'r2': 101}.
    None if the read structure is not in read structure notation or has more than two of either.
    """
    if (reads := parse(read_structure)) is None:
        return None

    def is_index_read(read: list[tuple[int, str]]) -> bool:
        types = {segment_type for _, segment_type in read}
        return "B" in types and "T" not in types

    template_reads = [sum(length for length, _ in read) for read in reads if not is_index_read(read)]
    index_reads = [sum(length for length, _ in read) for read in reads if is_index_read(read)]
    if len(template_reads) > 2 or len(index_reads) > 2:
        return None
    return dict(zip(("r1", "r2"), template_reads)) | dict(zip(("i1", "i2"), index_reads))
