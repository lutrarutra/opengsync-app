from typing import ClassVar

import pandas as pd
from fastapi.responses import Response

from opengsync_db import categories as C, SyncSession

from ....components.inputs.spreadsheet import SpreadsheetInputField
from .SampleLinksWorkflow import SampleLinksWorkflowStep, SampleLinksWorkflow


class MuxStepForm(SampleLinksWorkflowStep):
    """Multiplexing of the links of the libraries of some mux types, as in the library annotation workflow.

    A row per sample in a pool: its values apply to the sample's links to every library of the pool with these
    mux types. Rows start with the values of the links that stay. Subclasses define the spreadsheet, the routes
    (each form registers its own), and ``validate_mux``.
    """
    mux_types: ClassVar[tuple[C.MUXType, ...]] = ()
    # Spreadsheet column -> link_table column
    value_columns: ClassVar[dict[str, str]] = {}
    spreadsheet: SpreadsheetInputField

    @classmethod
    def is_applicable(cls, workflow: SampleLinksWorkflow) -> bool:  # type: ignore[override]
        return not workflow.mux_rows(cls.mux_types).empty

    def __init__(self, workflow: SampleLinksWorkflow) -> None:
        super().__init__(workflow=workflow)
        self.setup_columns()
        self.spreadsheet.configure(csrf_token=self.csrf_token_value, post_url=self.post_url, df=self.mux_table())

    def setup_columns(self) -> None:
        """Adds columns that depend on the rows; the spreadsheet's own columns otherwise."""

    def link_column(self, column: str, row: pd.Series) -> str:
        """The ``link_table`` column of a spreadsheet column, for a row: per mux type in subclasses."""
        return self.value_columns[column]

    def rows(self) -> pd.DataFrame:
        """The links of this step, indexed like ``link_table``."""
        return self.workflow.mux_rows(self.mux_types)

    def display_rows(self, rows: pd.DataFrame) -> pd.DataFrame:
        """The rows whose values are shown, the first one of each sample in a pool."""
        return rows

    def mux_table(self) -> pd.DataFrame:
        rows = self.display_rows(self.rows()).drop_duplicates(subset=["sample_label", "sample_pool"])
        table = pd.DataFrame({"sample_name": rows["sample_label"].values, "sample_pool": rows["sample_pool"].values})
        for column in self.value_columns:
            table[column] = [row[self.link_column(column, row)] for _, row in rows.iterrows()]
        return table

    def validate_mux(self, df: pd.DataFrame, session: SyncSession) -> None:
        raise NotImplementedError

    def apply(self, df: pd.DataFrame) -> None:
        """Write the values of each sample in a pool to its links."""
        link_table = self.workflow.tables["link_table"].reset_index(drop=True)
        values = df.set_index(["sample_name", "sample_pool"])
        rows = self.rows()
        for column in self.value_columns:
            for idx, row in rows.iterrows():
                link_column = self.link_column(column, row)
                if link_table[link_column].dtype != object:
                    link_table[link_column] = link_table[link_column].astype(object)
                value = values.at[(row["sample_label"], row["sample_pool"]), column]
                link_table.at[idx, link_column] = None if pd.isna(value) else str(value)
        self.workflow.tables["link_table"] = link_table

    def submit(self, session: SyncSession) -> Response:
        df = self.spreadsheet.data
        expected = set(zip(self.mux_table()["sample_name"], self.mux_table()["sample_pool"]))
        if missing := sorted(expected - set(zip(df["sample_name"], df["sample_pool"]))):
            self.spreadsheet.add_general_error(
                "Every sample of a pool needs a row: " + ", ".join(f"{name} ({pool})" for name, pool in missing)
            )
            self.assert_valid()
        self.validate_mux(df, session)
        self.assert_valid()
        self.apply(df)
        return self.workflow.get_next_step(self).make_response()
