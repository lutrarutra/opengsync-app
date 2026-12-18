"""Spreadsheet columns and checks for the multiplexing annotation of samples in their pools, per mux type.

Each spreadsheet has a row per sample in a pool ("sample_name", "sample_pool") and the columns of its mux type.
The ``validate_*`` functions clean up the values in place and add cell errors to the spreadsheet; callers assert
the form valid afterwards. Shared by the library annotation workflow and the sample links workflow.
"""
import re

import pandas as pd

from opengsync_db import models, categories as C, queries as Q, SyncSession

from ...utils import parsing, barcodes
from ...components.inputs.spreadsheet import SpreadsheetInputField
from ...components.tables import (
    TextColumn, DropdownColumn, SpreadSheetColumn, DuplicateCellValue, InvalidCellValue, MissingCellValue,
)
from . import kit_columns


def _pool_columns() -> list[SpreadSheetColumn]:
    return [
        TextColumn("sample_name", "Sample Name", 300, required=True, read_only=True),
        TextColumn("sample_pool", "Multiplexing Pool", 300, required=True, read_only=True),
    ]


# ── 10X On-Chip Multiplexing ───────────────────────────────────────────

OCM_BARCODES = [f"OB{i}" for i in range(1, 5)]


def ocm_columns() -> list[SpreadSheetColumn]:
    return _pool_columns() + [
        TextColumn("barcode_id", "Barcode ID", 200, required=True, max_length=models.links.SampleLibraryLink.MAX_MUX_FIELD_LENGTH, clean_up_fnc=lambda x: str(x).strip().upper()),
    ]


def validate_ocm(spreadsheet: SpreadsheetInputField, df: pd.DataFrame, unique: bool | pd.Series = True) -> None:
    """'Barcode ID' becomes 'OB<n>', one of OB1-OB4, once per pool.

    ``unique``: whether a row's barcode must be unique in its pool, per row as a Series aligned with ``df``. Not with
    antibody hashing on top (TENX_OCM_ABC_HASH): the hashed samples of an on-chip channel share its barcode.
    """
    def padded_barcode_id(s: str) -> str:
        number = ''.join(filter(str.isdigit, s))
        return f"OB{number}"

    df["barcode_id"] = df["barcode_id"].apply(lambda s: padded_barcode_id(s) if pd.notna(s) else None)
    if not isinstance(unique, pd.Series):
        unique = pd.Series(unique, index=df.index)
    duplicate_annotation = df.duplicated(subset=["sample_pool", "barcode_id"], keep=False) & unique.astype(bool)

    for idx, row in df.iterrows():
        if duplicate_annotation.at[idx]:
            spreadsheet.add_error(idx, "barcode_id", DuplicateCellValue("Duplicate 'Barcode ID' in the same 'Sample Pool' is not allowed."))
            continue

        if row["barcode_id"] not in OCM_BARCODES:
            spreadsheet.add_error(idx, "barcode_id", InvalidCellValue(f"Barcode ID must be one of {OCM_BARCODES}."))


# ── Parse Biosciences wells ────────────────────────────────────────────

def parse_columns() -> list[SpreadSheetColumn]:
    return _pool_columns() + [
        TextColumn("well", "Well", 200, required=True, max_length=models.links.SampleLibraryLink.MAX_MUX_FIELD_LENGTH, clean_up_fnc=lambda x: str(x).strip().upper()),
    ]


def validate_parse(spreadsheet: SpreadsheetInputField, df: pd.DataFrame) -> None:
    """A 'Well' once per pool."""
    duplicate_annotation = df.duplicated(subset=["sample_pool", "well"], keep=False)
    for idx, _ in df.iterrows():
        if duplicate_annotation.at[idx]:
            spreadsheet.add_error(idx, "well", DuplicateCellValue("Duplicate 'Well' in the same 'Sample Pool' is not allowed."))


# ── 10X Flex probe barcodes ────────────────────────────────────────────

FLEX_MAX_BARCODE = {
    C.ServiceType.TENX_SC_4_PLEX_FLEX.id: 4,
    C.ServiceType.TENX_SC_16_PLEX_FLEX.id: 16,
}


def flex_columns() -> list[SpreadSheetColumn]:
    return _pool_columns() + [
        TextColumn("barcode_id", "Barcode ID", 200, required=True, max_length=models.links.SampleLibraryLink.MAX_MUX_FIELD_LENGTH),
    ]


def validate_flex(spreadsheet: SpreadsheetInputField, df: pd.DataFrame, max_barcode: int | None | pd.Series) -> None:
    """Normalise BC-style 'bc1' / '1' / 'BC01' to 'BC001' and check the barcode exists for the Flex kit.

    Other barcodes (e.g. Flex v2 'A-F01') are taken as-is. Multiple barcodes per sample are separated by ';'.
    ``max_barcode``: the highest BC number of the kit (``FLEX_MAX_BARCODE``), per row as a Series aligned with ``df``.
    """
    for idx, row in df.iterrows():
        if pd.isna(barcode_id := row["barcode_id"]):
            continue
        if not (parts := [b.strip() for b in str(barcode_id).split(";") if b.strip()]):
            spreadsheet.add_error(idx, "barcode_id", InvalidCellValue("'Barcode ID' is empty."))
            continue
        limit = max_barcode.at[idx] if isinstance(max_barcode, pd.Series) else max_barcode
        limit = None if limit is None or pd.isna(limit) else int(limit)
        cleaned = []
        for barcode in parts:
            if (match := re.fullmatch(r"(?:BC)?0*(\d{1,3})", barcode.upper())) is None:
                cleaned.append(barcode)
            elif int(match.group(1)) == 0:
                spreadsheet.add_error(idx, "barcode_id", InvalidCellValue(f"'{barcode}' is not a Flex probe barcode, expected e.g. 'BC001'."))
            elif limit is not None and int(match.group(1)) > limit:
                spreadsheet.add_error(idx, "barcode_id", InvalidCellValue(f"Barcode must be between BC001 and BC{limit:03d} for this Flex kit."))
            else:
                cleaned.append(f"BC{int(match.group(1)):03d}")
        df.at[idx, "barcode_id"] = ";".join(cleaned)

    duplicated = df.duplicated(subset=["sample_pool", "barcode_id"] if "sample_pool" in df.columns else ["barcode_id"], keep=False) & pd.notna(df["barcode_id"])
    for idx, _ in df.iterrows():
        if duplicated.at[idx]:
            spreadsheet.add_error(idx, "barcode_id", DuplicateCellValue("Duplicate 'Barcode ID' in the same 'Sample Pool' is not allowed."))


def flex_abc_barcodes(values: pd.Series) -> pd.Series:
    """The barcodes of a Flex antibody capture library: its probe barcodes 'BC<nnn>' are 'AB<nnn>'."""
    return values.str.replace(r"(?<![^;])BC(?=\d{3}(?:;|$))", "AB", regex=True)


def flex_gex_barcodes(values: pd.Series) -> pd.Series:
    """The probe barcodes 'BC<nnn>' of the barcodes 'AB<nnn>' of a Flex antibody capture library."""
    return values.str.replace(r"(?<![^;])AB(?=\d{3}(?:;|$))", "BC", regex=True)


# ── 10X oligo cell tagging (CMO/HTO/LMO) and antibody hashing ─────────

def oligo_columns(ocm: bool = False) -> list[SpreadSheetColumn]:
    """``ocm``: with the on-chip barcode of each sample (TENX_OCM_ABC_HASH), read only, entered in the step before."""
    return [
        TextColumn("sample_name", "Sample Name", 170, required=True, read_only=True),
        TextColumn("sample_pool", "Multiplexing Pool", 170, required=True, read_only=True),
    ] + ([
        TextColumn("ocm_barcode_id", "OCM Barcode", 110, read_only=True),
    ] if ocm else []) + [
        kit_columns.feature_kit_column("kit_id", "Kit", 250, types=[C.FeatureType.CMO]),
        TextColumn("feature", "Feature", 150, max_length=models.Feature.name.type.length, clean_up_fnc=lambda x: parsing.make_alpha_numeric(x)),
        TextColumn("barcode", "Sequence", 200, max_length=models.Feature.sequence.type.length, clean_up_fnc=barcodes.clean_sequence, validation_fnc=barcodes.check_sequence),
        TextColumn("pattern", "Pattern", 180, max_length=models.Feature.pattern.type.length, clean_up_fnc=lambda x: x.strip() if pd.notna(x) else None),
        DropdownColumn("read", "Read", 80, choices=["R2", "R1"]),
    ]


def validate_oligo(
    spreadsheet: SpreadsheetInputField, df: pd.DataFrame, session: SyncSession, subpool_column: str | None = None,
) -> tuple[pd.Series, pd.Series]:
    """Each row is a kit oligo ('Kit' + 'Feature') or a custom one ('Sequence' + 'Pattern' + 'Read'), unique per pool.

    ``subpool_column``: oligos are unique per pool and value of this column instead, e.g. the on-chip barcode of
    antibody hashtags within on-chip channels (TENX_OCM_ABC_HASH).
    Adds the kit identifiers as "kit" and fills "barcode", "pattern" and "read" of kit oligos from the kit.
    Returns the masks of the custom and of the kit oligos.
    """
    pool_columns = ["sample_pool"] + ([subpool_column] if subpool_column is not None else [])
    # Kits are selected by id, the stored tables keep their identifiers
    df["kit"] = kit_columns.identifiers_column(df, "kit_id")
    kit_feature = pd.notna(df["kit"]) & pd.notna(df["feature"])
    custom_feature = pd.notna(df["barcode"]) & pd.notna(df["pattern"]) & pd.notna(df["read"])
    # 'Feature' names the oligo in a kit; for custom oligos it is an optional label
    invalid_feature = pd.notna(df["kit"]) & (pd.notna(df["barcode"]) | pd.notna(df["pattern"]) | pd.notna(df["read"]))

    kit_identifiers = df["kit"].dropna().unique().tolist()
    kits: dict[str, tuple[models.FeatureKit, pd.DataFrame]] = dict()

    for identifier in kit_identifiers:
        kit = session.get_one(Q.feature_kit.select(identifier=identifier))
        kit_df = session.get_pandas(
            Q.pd.feature_kit_features(kit.id),
            limit=None,
        )
        kits[identifier] = (kit, kit_df)

    duplicate_oligo = (
        (df.duplicated(subset=pool_columns + ["barcode", "pattern", "read"], keep=False) & custom_feature) |
        (df.duplicated(subset=pool_columns + ["kit", "feature"], keep=False) & kit_feature)
    )

    for identifier, (kit, kit_df) in kits.items():
        view = df[df["kit"].eq(identifier).fillna(False)]
        kit_df["barcode"] = kit_df["sequence"]
        mask = kit_df["name"].isin(view["feature"])

        for _, kit_row in kit_df[mask].iterrows():
            df.loc[
                df["kit"].eq(identifier).fillna(False) & df["feature"].eq(kit_row["name"]).fillna(False),
                ["barcode", "pattern", "read"]
            ] = kit_row[["barcode", "pattern", "read"]].values

    either = "must have either 'Kit' + 'Feature' or 'Sequence' + 'Pattern' + 'Read' ('Feature' optional) specified."
    not_both = "must have either 'Kit' + 'Feature' or 'Sequence' + 'Pattern' + 'Read' specified, not both."
    oligo_columns_ = ["kit_id", "feature", "barcode", "pattern", "read"]

    for idx, row in df.iterrows():
        if kit_feature.at[idx]:
            identifier = row["kit"]
            kit, kit_df = kits[identifier]
            if pd.notna(row["feature"]):
                if row["feature"] not in kit_df["name"].values:
                    spreadsheet.add_error(idx, "feature", InvalidCellValue(f"Feature '{row['feature']}' not found in kit '{identifier}'"))
                    continue

        # Not defined custom nor kit feature
        if (not custom_feature.at[idx] and not kit_feature.at[idx]):
            for col in oligo_columns_:
                spreadsheet.add_error(idx, col, MissingCellValue(either))

        # Defined both custom and kit feature
        elif custom_feature.at[idx] and kit_feature.at[idx]:
            for col in oligo_columns_:
                spreadsheet.add_error(idx, col, InvalidCellValue(not_both))

        elif invalid_feature.at[idx]:
            for col, value_col in (("kit_id", "kit"), ("barcode", "barcode"), ("pattern", "pattern"), ("read", "read")):
                if pd.notna(row[value_col]):
                    spreadsheet.add_error(idx, col, InvalidCellValue(not_both))

        if duplicate_oligo.at[idx]:
            for col in ("barcode", "pattern", "read", "kit_id", "feature"):
                spreadsheet.add_error(idx, col, DuplicateCellValue("Definitions must be unique for each sample."))

    return custom_feature, kit_feature
