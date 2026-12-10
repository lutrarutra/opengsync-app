"""Read structures (Picard notation): parsing and cycles per sequencing read."""

import pytest

from opengsync_db.core import read_structures


@pytest.mark.parametrize("read_structure, cycles", [
    ("151T,8B,8B,151T", {"r1": 151, "i1": 8, "i2": 8, "r2": 151}),
    ("151T,8B12M,8B,151T", {"r1": 151, "i1": 20, "i2": 8, "r2": 151}),
    ("6M4S91T,12B,12B,101S", {"r1": 101, "i1": 12, "i2": 12, "r2": 101}),
    ("5M2S94T,10B,10B,5M2S94T", {"r1": 101, "i1": 10, "i2": 10, "r2": 101}),
    ("28T,10B,10B,90T", {"r1": 28, "i1": 10, "i2": 10, "r2": 90}),
    # Index reads have a B and no T segment, all others are R1/R2, whatever the number of reads
    ("8B143T,8B,8B,151T", {"r1": 151, "i1": 8, "i2": 8, "r2": 151}),
    ("151T,8B,151T", {"r1": 151, "i1": 8, "r2": 151}),
    ("101T,8B", {"r1": 101, "i1": 8}),
    ("101T", {"r1": 101}),
])
def test_cycles_per_read(read_structure: str, cycles: dict[str, int]):
    assert read_structures.cycles_per_read(read_structure) == cycles


@pytest.mark.parametrize("read_structure", ["R1:28", "28T,,90T", "0T", "28T,10X", "151T,151T,151T", "8B,8B,8B"])
def test_unreadable_read_structures(read_structure: str):
    assert read_structures.cycles_per_read(read_structure) is None
