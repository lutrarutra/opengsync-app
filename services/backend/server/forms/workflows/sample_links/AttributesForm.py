from fastapi import Depends, Response

from ....core import exceptions as exc
from ....components import inputs
from ....components.tables import TextColumn
from ...HTMXForm import RouteFunc, htmx_route
from ...common import sample_columns
from .SampleLinksWorkflow import SampleLinksWorkflowStep, SampleLinksWorkflow

SAMPLE_COLUMNS = ("sample_name",)


class AttributesForm(SampleLinksWorkflowStep):
    """Attributes of the new samples; samples a new name turned out to be keep theirs."""
    template_path = "workflows/sample_links/attributes.html"
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(
        columns=[TextColumn("sample_name", "Sample", 300, required=True, read_only=True)] + sample_columns.predefined_attribute_columns(),
        allow_col_rename=True, allow_new_cols=True, allow_new_rows=False,
    )

    def __init__(self, workflow: SampleLinksWorkflow) -> None:
        super().__init__(workflow=workflow)
        new_sample_table = workflow.tables["new_sample_table"]
        table = new_sample_table.loc[new_sample_table["sample_id"].isna()]
        table = table[["sample_name", *[col for col in table.columns if col.startswith("_attr_")]]].copy()
        # Custom attributes of an earlier submission get their own columns
        for col in table.columns:
            if col.startswith("_attr_") and (label := col.removeprefix("_attr_")) not in self.spreadsheet.columns.keys():
                self.spreadsheet.add_column(sample_columns.attribute_column(label))
        table.columns = table.columns.str.removeprefix("_attr_")
        self.spreadsheet.configure(csrf_token=self.csrf_token_value, post_url=self.post_url, df=table)

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "AttributesForm" = Depends(AttributesForm.Init()),
        ) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "AttributesForm" = Depends(AttributesForm.Validate()),
        ) -> Response:
            df = form.spreadsheet.data
            new_sample_table = form.workflow.tables["new_sample_table"]

            if not sample_columns.check_attribute_column_names(form.spreadsheet, df):
                raise exc.FormValidationException(form)

            expected = new_sample_table.loc[new_sample_table["sample_id"].isna(), "sample_name"]
            if missing := sorted(set(expected) - set(df["sample_name"].dropna())):
                form.spreadsheet.add_general_error(f"Sample(s) not found in the sample table: {', '.join(missing)}")

            sample_columns.add_attribute_columns(form.spreadsheet, df, SAMPLE_COLUMNS)
            sample_columns.check_attributes_filled(form.spreadsheet, df, SAMPLE_COLUMNS)
            form.assert_valid()

            df = sample_columns.clean_attributes(df)

            # Replaced as a whole, so that columns removed since an earlier submission are gone
            new_sample_table = new_sample_table[[col for col in new_sample_table.columns if not col.startswith("_attr_")]].copy()
            for _, row in df.iterrows():
                for col in df.columns:
                    if col in SAMPLE_COLUMNS or df[col].isna().all():
                        continue
                    new_sample_table.loc[new_sample_table["sample_name"] == row["sample_name"], f"_attr_{col}"] = row[col]

            form.workflow.tables["new_sample_table"] = new_sample_table
            return form.workflow.get_next_step(form).make_response()
        return route
