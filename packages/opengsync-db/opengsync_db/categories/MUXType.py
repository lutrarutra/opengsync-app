from dataclasses import dataclass

from .ExtendedEnum import DBEnum, ExtendedEnum


@dataclass(eq=False, frozen=True)
class MUXTypeEnum(DBEnum):
    label: str
    abbreviation: str
    mux_columns: list[str]

class MUXType(ExtendedEnum):
    label: str
    abbreviation: str
    mux_columns: list[str]
    CUSTOM = MUXTypeEnum(0, "Custom", "Custom", ["barcode"])
    TENX_OLIGO = MUXTypeEnum(1, "10X Oligo-based Cell Tagging (CMO/HTO/LMO..) Multiplexing", "Oligo", ["barcode", "read", "pattern"])
    TENX_ON_CHIP = MUXTypeEnum(2, "10X On-Chip Multiplexing", "OCM", ["barcode"])
    TENX_FLEX_PROBE = MUXTypeEnum(3, "10X Flex Probe Multiplexing", "Flex", ["barcode"])
    TENX_ABC_HASH = MUXTypeEnum(4, "10X Antibody-based Cell Hashing Multiplexing", "ABC", ["barcode", "read", "pattern"])
    PARSE_WELLS = MUXTypeEnum(5, "Parse Biosciences Well-based Multiplexing", "Parse", ["barcode"])
    # Two levels: an on-chip channel (OB1-OB4), and antibody hashtags within each channel. The hashtag keeps the
    # keys of TENX_ABC_HASH, the channel is "ocm_barcode".
    TENX_OCM_ABC_HASH = MUXTypeEnum(6, "10X On-Chip + Antibody-based Cell Hashing Multiplexing", "OCM+ABC", ["ocm_barcode", "barcode", "read", "pattern"])

    @property
    def select_name(self) -> str:
        return str(self.id)

    @classmethod
    def on_chip_types(cls) -> tuple["MUXType", ...]:
        """Types with an on-chip multiplexing level."""
        return (cls.TENX_ON_CHIP, cls.TENX_OCM_ABC_HASH)

    @classmethod
    def oligo_types(cls) -> tuple["MUXType", ...]:
        """Types with an oligo level (CMO/HTO/LMO tags or antibody hashtags): barcode, pattern and read."""
        return (cls.TENX_OLIGO, cls.TENX_ABC_HASH, cls.TENX_OCM_ABC_HASH)

    @property
    def is_on_chip(self) -> bool:
        return self in MUXType.on_chip_types()

    @property
    def is_oligo(self) -> bool:
        return self in MUXType.oligo_types()

    @property
    def is_abc_hash(self) -> bool:
        """Antibody hashtags in the antibody capture library."""
        return self in (MUXType.TENX_ABC_HASH, MUXType.TENX_OCM_ABC_HASH)

    @property
    def ocm_key(self) -> str | None:
        """The key of the on-chip barcode in a link's mux, None for types without an on-chip level."""
        if self == MUXType.TENX_OCM_ABC_HASH:
            return "ocm_barcode"
        if self == MUXType.TENX_ON_CHIP:
            return "barcode"
        return None
