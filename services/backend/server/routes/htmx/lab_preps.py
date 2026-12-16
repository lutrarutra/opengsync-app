import os
import io
from copy import copy

import pandas as pd
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import orm
from loguru import logger

from opengsync_db import models, SyncSession, queries as Q, categories as C, actions

from opengsync_db.core.blueprints import pd_transforms as T
from opengsync_db.transitions import run_operation, lab as lab_ops

from ...core import dependencies, responses, exceptions as exc, query_options
from ...utils.io import set_text
from ...utils import prep_table as prep_table_utils
from ...components.tables import (
    Table, TableState, Col, Text, Exact, Enum, Entity, Variant, related, StaticSpreadsheet, TextColumn,
)
from ... import forms

router = APIRouter(prefix="/lab_preps", tags=["lab_preps"])


LP = models.LabPrep
_FULL_NAME = Q.search.full_name(models.User)


class LabPrepTable(Table):
    key = "prep"
    model = models.LabPrep
    noun = "preps"
    load = (
        orm.selectinload(LP.creator),
        orm.selectinload(LP.libraries),
        orm.with_expression(LP._num_samples, LP.num_samples.expression),
        orm.with_expression(LP._num_libraries, LP.num_libraries.expression),
        orm.with_expression(LP._library_types, LP.library_types.expression),
    )
    columns = [
        Col("id", "ID", sort=True, search=Exact(LP.id), hideable=False, size=1),
        Col("name", "Name", sort=True, search=Text(LP.name, compact=True), hideable=False, size=4),
        Col("checklist", "Checklist", sort=LP.checklist_type, filter=Enum(C.LabChecklistType, column=LP.checklist_type), size=3),
        Col("service", "Service", sort=LP.service_type, filter=Enum(C.ServiceType, column=LP.service_type), size=2.5),
        Col("status", "Status", sort=True, filter=Enum(C.PrepStatus), size=3),
        Col("num_samples", "# Samples", sort=True, size=1),
        Col("num_libraries", "# Libraries", sort=True, size=1),
        Col(
            "creator", "Creator", size=3.5, display=False, hideable=False,
            sort=related(LP.creator, _FULL_NAME),
            search=Text(_FULL_NAME, models.User.email, via=LP.creator, weight=0.9),
            filter=Entity(models.User, via=LP.creator, option=query_options.user_option, search=(_FULL_NAME, models.User.email)),
        ),
        Col("library_types", "Library Types", size=3.5, filter=Enum(C.LibraryType, column=models.Library.type, via=LP.libraries, short=True)),
    ]
    variants = {
        "default": Variant(
            ["id", "name", "status", "checklist", "library_types", "num_libraries", "num_samples"],
            "components/tables/rows/lab_prep.html", sizes={"id": 2}, dom_id="lab_prep-table",
        ),
    }


@router.get("/render-table", name="render_lab_prep_table")
def render_lab_prep_table(
    state: TableState = Depends(LabPrepTable.params),
    current_user: models.User = Depends(dependencies.require_insider),
    session: SyncSession = Depends(dependencies.db_session),
):
    table = LabPrepTable(state, route="render_lab_prep_table", user=current_user)
    return table.render(session, Q.lab_prep.select())


@router.post("/{lab_prep_id}/uncomplete")
def uncomplete_lab_prep(
    lab_prep_id: int,
    request: Request,
    _admin: models.User = Depends(dependencies.require_admin),
    session: SyncSession = Depends(dependencies.db_session),
):
    """Revert a completed lab prep back to preparing (admins only, as the UI)."""
    lab_prep = session.get_one(Q.lab_prep.select(id=lab_prep_id))
    if lab_prep.status != C.PrepStatus.COMPLETED:
        raise exc.BadRequestException("Only completed preps can be uncompleted.")
    if lab_prep.is_qc:
        actions.uncomplete_qc_prep(session, lab_prep=lab_prep)
    else:
        with run_operation(session, lab_ops.UNCOMPLETE, subject=lab_prep):
            lab_prep.status = C.PrepStatus.PREPARING

    return responses.htmx_response(
        redirect=request.url_for("lab_prep_page", lab_prep_id=lab_prep.id),
        flash=responses.flash("Lab prep reverted to preparing!", "success"),
    )

@router.delete("/{lab_prep_id}/delete")
def delete_lab_prep(
    lab_prep_id: int,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
):
    """Delete a lab prep (only if still in PREPARING status)."""
    lab_prep = session.get_one(Q.lab_prep.select(id=lab_prep_id))

    if lab_prep.status != C.PrepStatus.PREPARING:
        return responses.htmx_response(
            redirect=request.url_for("lab_prep_page", lab_prep_id=lab_prep.id),
            flash=responses.flash("Cannot delete completed prep.", "warning"),
        )

    actions.delete_lab_prep(session, lab_prep=lab_prep)
    return responses.htmx_response(
        redirect=request.url_for("lab_preps_page"),
        flash=responses.flash("Lab prep deleted!", "success"),
    )

@router.delete("/{lab_prep_id}/remove-library")
def remove_library_from_prep(
    lab_prep_id: int,
    request: Request,
    library_id: int = Query(...),
    session: SyncSession = Depends(dependencies.db_session),
):
    """Remove a library from a lab prep."""
    lab_prep = session.get_one(Q.lab_prep.select(id=lab_prep_id))

    if lab_prep.status != C.PrepStatus.PREPARING:
        raise exc.BadRequestException("Cannot remove libraries from a completed prep.")

    library = session.get_one(Q.library.select(id=library_id))
    if library.lab_prep_id != lab_prep.id:
        raise exc.NotFoundException("Library is not part of this lab prep.")
    actions.remove_library_from_prep(session, lab_prep_id=lab_prep.id, library_id=library.id)

    return responses.htmx_response(
        # redirect=request.url_for("lab_prep_page", lab_prep_id=lab_prep.id),
        flash=responses.flash("Library removed!", "success"),
    )


@router.get("/{lab_prep_id}/checklist")
def render_lab_prep_checklist(
    lab_prep_id: int,
    session: SyncSession = Depends(dependencies.db_session),
):
    lab_prep = session.get_one(
        Q.lab_prep.select(id=lab_prep_id).options(
            orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.sample_links),
            orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.indices),
            orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.protocol),
            orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.seq_request),
        )
    )
    checklist = lab_prep.get_checklist()
    # Requests of the prep's libraries (deduplicated) with their submission layouts, for printing
    layout = orm.selectinload(models.SeqRequest.submission_layout)
    seq_requests = session.get_all(
        Q.seq_request.select().where(
            models.SeqRequest.id.in_({library.seq_request_id for library in lab_prep.libraries})
        ).options(
            orm.selectinload(models.SeqRequest.requestor),
            layout.selectinload(models.SampleSubmissionLayout.sample),
            layout.selectinload(models.SampleSubmissionLayout.library),
            layout.selectinload(models.SampleSubmissionLayout.pool),
        ), order_by=models.SeqRequest.id.asc(), limit=None
    )
    return responses.htmx_response(
        template="components/checklists/lab_prep.html",
        lab_prep=lab_prep, seq_requests=seq_requests, **checklist
    )

@router.get("/{lab_prep_id}/mux-spreadsheet")
def render_lab_prep_mux_spreadsheet(
    lab_prep_id: int,
    session: SyncSession = Depends(dependencies.db_session),
):
    df = T.lab_prep_pooling_table(
        session.get_pandas(Q.pd.lab_prep_pooling_table(lab_prep_id), limit=None),
        expand_mux_=False,
    )

    df = df.sort_values(by=["sample_id"])

    mux_table = {
        "sample_name": [],
        "library_name": [],
        "sample_pool": [],
        "barcode": [],
        "pattern": [],
        "read": []
    }

    for _, row in df.iterrows():
        if row["mux_type"] is None:
            continue
        
        mux_table["sample_name"].append(row["sample_name"])
        mux_table["library_name"].append(row["library_name"])
        mux_table["sample_pool"].append(row["sample_pool"])
        if (mux := row.get("mux")) is None:
            mux_table["barcode"].append(None)
            mux_table["pattern"].append(None)
            mux_table["read"].append(None)
        else:
            mux_table["barcode"].append(mux.get("barcode"))
            mux_table["pattern"].append(mux.get("pattern"))
            mux_table["read"].append(mux.get("read"))

    df = pd.DataFrame(mux_table)
    if df["pattern"].isna().all():
        df = df.drop(columns=["pattern"])
    if df["read"].isna().all():
        df = df.drop(columns=["read"])
        
    columns = []
    for col in df.columns:
        columns.append(
            TextColumn(
                col,
                col.replace("_", " ").title().replace("Id", "ID").replace("Cmo", "CMO"),
                {
                    "sample_name": 250,
                    "library_name": 300,
                    "sample_pool": 200,
                    "barcode": 100,
                    "read": 80,
                    "pattern": 150
                }.get(col, 100),
                max_length=1000
            )
        )

    spreadsheet = StaticSpreadsheet(df, columns=columns, id=f"lab_prep_mux_table-{lab_prep_id}")
    return responses.htmx_response(content=spreadsheet.render())


def _write_submission_layout_sheet(workbook, rows: list[prep_table_utils.SubmissionLayoutRow]) -> None:
    """Where each library was handed in, one row per prep_table row; rows with a note cannot be pasted as they are."""
    from openpyxl import styles as openpyxl_styles
    from openpyxl.utils import get_column_letter

    sheet = workbook.create_sheet(prep_table_utils.SUBMISSION_LAYOUT_SHEET, index=workbook.sheetnames.index("prep_table") + 1)
    sheet.append(prep_table_utils.SUBMISSION_LAYOUT_COLUMNS)
    for cell in sheet[1]:
        cell.font = openpyxl_styles.Font(bold=True)

    attention = openpyxl_styles.PatternFill(start_color="ffe5b4", end_color="ffe5b4", fill_type="solid")
    for i, row in enumerate(rows, start=2):
        values = [
            row.library.id, row.library.name, row.library.seq_request.identifier,
            row.submitted_as, row.plate, row.plate_well, row.note,
        ]
        for col, value in enumerate(values, start=1):
            set_text(sheet.cell(row=i, column=col), value if value != "" else None)
        if row.note:
            for col in range(1, len(values) + 1):
                sheet.cell(row=i, column=col).fill = attention

    widths = {"library_id": 11, "library_name": 40, "request": 12, "submitted_as": 13, "plate": 30, "plate_well": 12, "note": 70}
    for col, name in enumerate(prep_table_utils.SUBMISSION_LAYOUT_COLUMNS, start=1):
        sheet.column_dimensions[get_column_letter(col)].width = widths[name]
    sheet.freeze_panes = "A2"


@router.get("/{lab_prep_id}/prep-spreadsheet-template")
def download_lab_prep_spreadsheet_template(
    lab_prep_id: int,
    direction: str = Query("rows", description="Whether to return the template in rows or columns format"),
    checklist: C.LabChecklistType | None = Depends(dependencies.parse_enum_id(enum_type=C.LabChecklistType, query_param="checklist_id")),
    session: SyncSession = Depends(dependencies.db_session),
):
    import openpyxl
    from openpyxl import styles as openpyxl_styles
    from openpyxl.utils import get_column_letter

    if direction not in ("rows", "columns"):
        raise exc.BadRequestException(f"Invalid direction: {direction}")
    
    lab_prep = session.get_one(
        Q.lab_prep.select(id=lab_prep_id).options(
            orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.sample_links),
            orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.indices),
            orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.seq_request).selectinload(models.SeqRequest.requestor),
            orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.seq_request).selectinload(models.SeqRequest.submission_layout),
        )
    )

    checklist = checklist or lab_prep.checklist_type

    filepath = os.path.join("/static", "resources", "templates", "library_prep", checklist.prep_file_name)

    if not os.path.exists(filepath):
        logger.error(f"File not found: {filepath}")
        raise FileNotFoundError(f"Template file not found: {filepath}")

    template = openpyxl.load_workbook(filepath)

    n = 12 if direction == "rows" else 8
    pattern = [True] * n + [False] * n

    def if_color(i):
        return pattern[i]

    prep_table = template["prep_table"]
    column_mapping: dict[str, str] = {}

    # Libraries in the order they were handed in, so the submission_layout sheet's plate/plate_well can be pasted here
    submission_rows = prep_table_utils.submission_layout_rows(lab_prep.libraries, direction)
    libraries = [row.library for row in submission_rows]

    # Plates of several requests or plates: a 'plate' column to paste them into. Appended, as inserting a column
    # would not move the template's formulas.
    headers = [cell.value for cell in prep_table[1]]
    if prep_table_utils.num_submission_plates(submission_rows) > 1 and "plate" not in headers:
        last_header = max(i for i, header in enumerate(headers, start=1) if header)
        column = last_header + 1
        # Columns without a header may hold helper values (e.g. WGS_COV): only take an empty one
        if any(cell.value is not None for cell in next(prep_table.iter_cols(min_col=column, max_col=column))):
            column = prep_table.max_column + 1
        prep_table.cell(row=1, column=column, value="plate")._style = copy(prep_table.cell(row=1, column=last_header)._style)

    for col_i in range(0, min(prep_table.max_column, 96)):
        col = get_column_letter(col_i + 1)
        column_name = prep_table[f"{col}1"].value
        column_mapping[column_name] = col
        
        for row_idx, cell in enumerate(prep_table[col][1:]):
            if if_color(row_idx % (n * 2)):
                cell.fill = openpyxl_styles.PatternFill(start_color="ced4da", end_color="ced4da", fill_type="solid")
            else:
                cell.fill = openpyxl_styles.PatternFill(start_color="ffffff", end_color="ffffff", fill_type="solid")

    for row_idx, cell in enumerate(prep_table[column_mapping["plate_well"]][1:]):
        if row_idx > 95:
            break
        cell.value = models.Plate.well_identifier(row_idx, num_cols=12, num_rows=8, flipped=direction == "columns")

    for row_idx, cell in enumerate(prep_table[column_mapping["index_well"]][1:]):
        if row_idx > 95:
            break
        cell.value = models.Plate.well_identifier(row_idx, num_cols=12, num_rows=8, flipped=direction == "columns")
        
    for i, library in enumerate(libraries):
        library_id_cell = prep_table[f"{column_mapping['library_id']}{i + 2}"]
        library_name_cell = prep_table[f"{column_mapping['library_name']}{i + 2}"]
        requestor_cell = prep_table[f"{column_mapping['requestor']}{i + 2}"]
        sequence_i7_cell = prep_table[f"{column_mapping['sequence_i7']}{i + 2}"]
        sequence_i5_cell = prep_table[f"{column_mapping['sequence_i5']}{i + 2}"]
        # kit_i7_cell = active_sheet[f"{column_mapping['kit_i7']}{i + 2}"]
        # kit_i5_cell = active_sheet[f"{column_mapping['kit_i5']}{i + 2}"]
        name_i7_cell = prep_table[f"{column_mapping['name_i7']}{i + 2}"]
        name_i5_cell = prep_table[f"{column_mapping['name_i5']}{i + 2}"]
        library_id_cell.value = library.id
        set_text(library_name_cell, library.name)
        set_text(requestor_cell, library.seq_request.requestor.name)
        if len(library.indices) > 0:
            # One value per index, as the prep table is read; a well would not belong to every index
            set_text(name_i7_cell, prep_table_utils.joined_names(library, "i7") or None)
            set_text(name_i5_cell, prep_table_utils.joined_names(library, "i5") or None)
            prep_table[f"{column_mapping['index_well']}{i + 2}"].value = None
        sequence_i7_cell.value = library.sequences_i7_str(prep_table_utils.SEPARATOR)
        sequence_i5_cell.value = library.sequences_i5_str(prep_table_utils.SEPARATOR)

    _write_submission_layout_sheet(template, submission_rows)

    if "FLEX_table" in template.sheetnames:
        flex_table = template["FLEX_table"]
        column_mapping: dict[str, str] = {}
    
        for col_i in range(0, min(flex_table.max_column, 96)):
            col = get_column_letter(col_i + 1)
            column_name = flex_table[f"{col}1"].value
            column_mapping[column_name] = col

        i = 2
        for library in lab_prep.libraries:
            if library.type == C.LibraryType.TENX_SC_GEX_FLEX:
                for sample_link in library.sample_links:
                    if sample_link.sample.status == C.SampleStatus.REJECTED:
                        continue
                    sample_num_cell = flex_table[f"{column_mapping['sample_num']}{i}"]
                    sample_name_cell = flex_table[f"{column_mapping['sample_name']}{i}"]
                    sample_num_cell.value = i - 1
                    set_text(sample_name_cell, sample_link.sample.name)
                    i += 1

    if "10X_table" in template.sheetnames:
        tenx_table = template["10X_table"]
        column_mapping: dict[str, str] = {}
    
        for col_i in range(0, min(tenx_table.max_column, 96)):
            col = get_column_letter(col_i + 1)
            column_name = tenx_table[f"{col}1"].value
            column_mapping[column_name] = col

        i = 2
        for library in lab_prep.libraries:
            if library.type in (C.LibraryType.TENX_SC_GEX_3PRIME, C.LibraryType.TENX_SC_GEX_5PRIME):
                for sample_link in library.sample_links:
                    if sample_link.sample.status == C.SampleStatus.REJECTED:
                        continue
                    sample_num_cell = tenx_table[f"{column_mapping['sample_num']}{i}"]
                    sample_name_cell = tenx_table[f"{column_mapping['sample_name']}{i}"]
                    library_name_cell = tenx_table[f"{column_mapping['library_name']}{i}"]
                    library_id_cell = tenx_table[f"{column_mapping['library_id']}{i}"]
                    requestor_cell = tenx_table[f"{column_mapping['requestor']}{i}"]

                    sample_num_cell.value = i - 1
                    set_text(sample_name_cell, sample_link.sample.name)
                    set_text(library_name_cell, library.name)
                    library_id_cell.value = library.id
                    set_text(requestor_cell, library.seq_request.requestor.name)
                    i += 1
            
    bytes_io = io.BytesIO()
    template.save(bytes_io)
    bytes_io.seek(0)

    return responses.bytes_response(
        data=bytes_io,
        filename=f"{lab_prep.name}_{lab_prep.checklist_type.abbreviation}_{direction}.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

QC_FAILED_FIELD = "qc_failed_"
"""Prefix of the completion form's checkbox per library of a QC prep (`qc_failed_<library id>`)."""


@router.post("/{lab_prep_id}/complete")
def complete_lab_prep(
    lab_prep_id: int,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
):
    """Mark a lab prep as completed. For a QC prep, each ticked `qc_failed_<library id>` field of the
    completion form marks a library that failed QC; the other libraries awaiting QC pass."""
    lab_prep = session.get_one(
        Q.lab_prep.select(id=lab_prep_id),
        options=[
            orm.selectinload(models.LabPrep.pools),
            orm.selectinload(models.LabPrep.libraries).selectinload(
                models.Library.seq_request
            ).selectinload(models.SeqRequest.libraries),
        ],
    )

    if lab_prep.is_qc:
        if lab_prep.status != C.PrepStatus.PREPARING:
            raise exc.BadRequestException("Lab prep is already completed.")
        if not lab_prep.libraries or lab_prep.prep_file is None:
            raise exc.BadRequestException("Add libraries and submit the prep table before completing the QC prep.")
        # One field per library: the form middleware keeps a single value per field name
        form_data = getattr(request.state, "form_data", None) or {}
        try:
            failed_library_ids = {int(key.removeprefix(QC_FAILED_FIELD)) for key in form_data if key.startswith(QC_FAILED_FIELD)}
        except ValueError:
            raise exc.BadRequestException("Invalid library id.")
        awaiting_qc = {library.id for library in lab_prep.libraries if library.status in C.LibraryStatus.qc_in_prep()}
        if not failed_library_ids <= awaiting_qc:
            raise exc.BadRequestException("Only libraries awaiting QC in this prep can be marked failed.")
        finished = actions.complete_qc_prep(session, lab_prep=lab_prep, failed_library_ids=failed_library_ids)
        message = "QC prep completed!"
        if failed_library_ids:
            message += f" {len(failed_library_ids)} library(ies) failed QC."
        if finished:
            message += f" Finished request(s): {', '.join(seq_request.name for seq_request in finished)}."
        return responses.htmx_response(
            redirect=request.url_for("lab_prep_page", lab_prep_id=lab_prep.id),
            flash=responses.flash(message, "success"),
        )

    with run_operation(session, lab_ops.COMPLETE, subject=lab_prep):
        for pool in lab_prep.pools:
            if pool.status < C.PoolStatus.STORED:
                pool.status = C.PoolStatus.STORED

        for library in lab_prep.libraries:
            if library.seq_request.submission_type == C.SubmissionType.QC_ONLY:
                continue  # QC-only requests are never prepared for sequencing
            is_prepared = all(
                sr_lib.status >= C.LibraryStatus.POOLED
                for sr_lib in library.seq_request.libraries
            )
            if is_prepared:
                library.seq_request.status = C.SeqRequestStatus.PREPARED

        lab_prep.status = C.PrepStatus.COMPLETED

    return responses.htmx_response(
        redirect=request.url_for("lab_prep_page", lab_prep_id=lab_prep.id),
        flash=responses.flash("Lab prep completed!", "success"),
    )


@router.get("/{lab_prep_id}/plates")
def render_lab_prep_plates(
    lab_prep_id: int,
    session: SyncSession = Depends(dependencies.db_session),
):
    """Render the plates for a lab prep."""
    plates = session.get_all(
        Q.plate.select(lab_prep_id=lab_prep_id).options(
            orm.selectinload(models.Plate.sample_links)
        ), limit=None
    )
    lab_prep = session.get_one(Q.lab_prep.select(id=lab_prep_id))
    return responses.htmx_response(template="components/plates.html", plates=plates, lab_prep=lab_prep)


@router.get("/{lab_prep_id}/mux-prep")
def lab_prep_mux_prep(
    lab_prep_id: int,
    mux_type_id: int | None = Query(None, description="MUX type ID"),
    session: SyncSession = Depends(dependencies.db_session),
    r=Depends(dependencies.redis),
    _=Depends(dependencies.require_insider),
):
    if mux_type_id is None:
        raise exc.BadRequestException("Missing mux_type_id query parameter.")

    from ...forms.workflows.mux_prep import MuxPrepWorkflow, OligoMuxForm, FlexMuxForm, OCMMuxForm

    if session.first(Q.lab_prep.select(id=lab_prep_id)) is None:
        raise exc.NotFoundException("Lab prep not found.")
    try:
        mux_type = C.MUXType.get(mux_type_id)
    except ValueError:
        raise exc.BadRequestException("Invalid multiplexing type.")

    workflow = MuxPrepWorkflow(step="Begin", lab_prep_id=lab_prep_id, mux_type_id=mux_type_id, r=r)
    if mux_type == C.MUXType.TENX_OLIGO:
        form = OligoMuxForm.build(workflow, session)
    elif mux_type == C.MUXType.TENX_FLEX_PROBE:
        form = FlexMuxForm.build(workflow, session)
    elif mux_type == C.MUXType.TENX_ON_CHIP:
        form = OCMMuxForm.build(workflow, session)
    else:
        raise exc.BadRequestException(f"Multiplexing type {mux_type} is not implemented.")

    return form.make_response()

router.include_router(forms.actions.UploadLibraryPrepSpreadsheetAction.Router())
router.include_router(forms.models.LabPrepForm.Router())