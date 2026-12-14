import os
import re
from uuid6 import uuid7
from datetime import datetime, timezone

import pandas as pd
from fastapi import Depends
from sqlalchemy import orm
from loguru import logger

from opengsync_db import models, SyncSession, queries as Q, categories as C
from opengsync_db.transitions import run_operation, lab as lab_ops

from ...core import exceptions as exc, responses, dependencies, config
from ...components import inputs
from ...utils import prep_table as prep_table_utils
from ...components.tables import (
    TextColumn,
    FloatColumn,
    IntegerColumn,
)
from ...components.tables.spreadsheet import (
    InvalidCellValue,
    MissingCellValue,
    DuplicateCellValue,
)
from ..HTMXForm import RouteFunc, FormFunc, htmx_route, HTMXForm


class UploadLibraryPrepSpreadsheetAction(HTMXForm):
    template_path = "actions/upload-prep_table.html"

    spreadsheet = inputs.file.SpreadsheetFileField(
        columns=[
            IntegerColumn("library_id", "library_id", 100, read_only=True),
            TextColumn("library_name", "library_name", 250, read_only=True),
            TextColumn("requestor", "requestor", 200, read_only=True),
            TextColumn("pool", "pool", 200),
            TextColumn("plate", "plate", 100, optional_col=True),
            TextColumn("plate_well", "plate_well", 150, clean_up_fnc=lambda x: x.strip().upper()),
            TextColumn("index_well", "index_well", 150),
            TextColumn("kit_i7", "kit_i7", 100),
            TextColumn("name_i7", "name_i7", 100),
            TextColumn("sequence_i7", "sequence_i7", 100),
            TextColumn("kit_i5", "kit_i5", 100),
            TextColumn("name_i5", "name_i5", 100),
            TextColumn("sequence_i5", "sequence_i5", 100),
            FloatColumn("lib_conc_ng_ul", "lib_conc_ng_ul", 100),
        ],
        # Readers of the stored prep file (reindex, pooling, protocol selection) read its prep_table sheet
        allowed_file_types=["xlsx"], sheet_name="prep_table", required=True,
    )

    def __init__(self, lab_prep: models.LabPrep) -> None:
        super().__init__()
        self.lab_prep = lab_prep
        self._context["lab_prep"] = lab_prep
        self._validated_df: pd.DataFrame | None = None

        rows = []
        for library in lab_prep.libraries:
            row = {
                "library_id": library.id,
                "library_name": library.name,
                "requestor": library.seq_request.requestor.name if library.seq_request else "",
                "pool": "",
                "plate": "",
                "plate_well": "",
                "index_well": "",
                "kit_i7": "",
                "name_i7": prep_table_utils.joined_names(library, "i7"),
                "sequence_i7": library.sequences_i7_str(prep_table_utils.SEPARATOR),
                "kit_i5": "",
                "name_i5": prep_table_utils.joined_names(library, "i5"),
                "sequence_i5": library.sequences_i5_str(prep_table_utils.SEPARATOR),
                "lib_conc_ng_ul": library.qubit_concentration if library.qubit_concentration else "",
            }
            rows.append(row)

        columns = [col.label for col in self.spreadsheet.columns.values()]
        df = pd.DataFrame(rows, columns=columns) if rows else pd.DataFrame(columns=columns)

        self.spreadsheet.configure(df=df, csrf_token=self.csrf_token_value)
        self.post_url = responses.url_for(f"{self.__class__.__name__}.Submit", lab_prep_id=lab_prep.id)

    @classmethod
    def Init(cls) -> FormFunc:
        def form(
            lab_prep_id: int,
            _=Depends(dependencies.require_insider),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> UploadLibraryPrepSpreadsheetAction:
            lab_prep = session.get_one(
                Q.lab_prep.select(id=lab_prep_id),
                options=[
                    orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.indices),
                    orm.selectinload(models.LabPrep.plates),
                    orm.selectinload(models.LabPrep.prep_file).selectinload(models.MediaFile.uploader),
                    orm.selectinload(models.LabPrep.libraries).selectinload(models.Library.seq_request).selectinload(models.SeqRequest.requestor),
                ],
            )
            return UploadLibraryPrepSpreadsheetAction(lab_prep=lab_prep)
        return form
    
    @htmx_route("GET", "/upload-prep-table/{lab_prep_id}")
    def Begin(cls) -> RouteFunc:
        def route(
            form: UploadLibraryPrepSpreadsheetAction = Depends(UploadLibraryPrepSpreadsheetAction.Init()),
        ):
            return form.make_response()
        return route

    @htmx_route("POST", "/upload-prep-table/{lab_prep_id}")
    def Submit(cls) -> RouteFunc:
        def route(
            current_user: models.User = Depends(dependencies.require_insider),
            form: UploadLibraryPrepSpreadsheetAction = Depends(UploadLibraryPrepSpreadsheetAction.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ):
            df = form.spreadsheet.data

            cols = [col.label for col in form.spreadsheet.columns.values()]
            for col in cols:
                if col not in df.columns:
                    df[col] = None

            prep_table = df.dropna(subset=["library_id", "library_name"], how="all")
            libraries = {library.id: library.name for library in form.lab_prep.libraries}

            # pandas treats blank wells as equal, so they would all be reported as duplicates of 'nan'
            duplicate_plate_well = prep_table.duplicated(subset=["plate_well", "plate"], keep=False) & prep_table["plate_well"].notna()

            # Wells of the 8x12 plates created below (A1-H12, optionally zero-padded)
            well_pattern = re.compile(r"^[A-H](0?[1-9]|1[0-2])$")

            for idx, row in prep_table.iterrows():
                plate_well = row.get("plate_well")
                if pd.notna(row.get("library_id")):
                    # Every library is placed on a plate (legacy crashed on a blank well)
                    if pd.isna(plate_well):
                        form.spreadsheet.add_error(idx, "plate_well", MissingCellValue("Plate Well is required."))
                    elif not well_pattern.match(str(plate_well).strip()):
                        form.spreadsheet.add_error(idx, "plate_well", InvalidCellValue(f"Invalid plate well '{plate_well}', must be A1-H12."))

                pool_val = row.get("pool")
                pool_val = str(pool_val).strip().lower() if pd.notna(pool_val) else ""
                if pool_val == "t":
                    continue

                if pd.notna(row.get("library_id")) and pd.isna(row.get("library_name")):
                    form.spreadsheet.add_error(idx, "library_name", MissingCellValue("Library Name is required when Library ID is provided"))
                    continue

                if duplicate_plate_well.at[idx]:
                    form.spreadsheet.add_error(
                        idx, ["plate_well", "plate"],
                        DuplicateCellValue(f"Plate Well+plate '{row['plate_well']}' is duplicated.")
                    )

                if pd.isna(row.get("library_id")):
                    continue

                try:
                    library_id = int(row["library_id"])
                except ValueError:
                    logger.error(f"Invalid library_id '{row['library_id']}' at row {idx}.")
                    form.spreadsheet.add_error(idx, "library_id", InvalidCellValue(f"Invalid library_id '{row['library_id']}'"))
                    continue

                for error in prep_table_utils.parse_barcodes(row).errors:
                    form.spreadsheet.add_error(idx, error.columns, InvalidCellValue(error.message))

                if library_id not in libraries:
                    form.spreadsheet.add_error(idx, "library_id", InvalidCellValue(f"Library ID '{library_id}' is not part of this prep."))
                elif libraries[library_id] != row["library_name"]:
                    form.spreadsheet.add_error(
                        idx, ["library_name", "library_id"],
                        InvalidCellValue(f"Library Name '{row['library_name']}' does not match the existing library name '{libraries[library_id]}'")
                    )

            if form.errors:
                raise exc.FormValidationException(form)

            hash = uuid7().__str__()
            media_folder = config.settings.app_config.media_folder
            file_dir = C.MediaFileType.LIBRARY_PREP_FILE.dir
            ext = form.spreadsheet.file_extension or "xlsx"
            filepath = os.path.join(media_folder, file_dir, f"{hash}.{ext}")

            size_bytes = len(form.spreadsheet.file_bytes)

            with run_operation(session, lab_ops.UPLOAD_TABLE, subject=form.lab_prep):
                form.lab_prep.plates.clear()

                # The user from the dependency is detached; the session may already hold it (e.g. as prep file uploader)
                owner = session.get_one(Q.user.select(id=current_user.id))

                # Only rows with a library are placed, so unused template rows create no plate
                for plate_name, _df in prep_table[prep_table["library_id"].notna()].groupby("plate", dropna=False):
                    if pd.isna(plate_name) or not str(plate_name).strip():
                        plate = session.save(
                            Q.plate.create(
                                name=f"P-{form.lab_prep.name}",
                                num_cols=12, num_rows=8,
                                owner=owner,
                            ),
                            flush=True,
                        )
                    else:
                        # Excel numbers read as floats when the column has blanks; legacy used int(plate)
                        plate_name = re.sub(r"^(\d+)\.0$", r"\1", str(plate_name).strip())
                        plate = session.save(
                            Q.plate.create(
                                # Pasted submission plates are long (request + plate name): cut to the column's length
                                name=f"P-{form.lab_prep.name}-{plate_name}"[:models.Plate.name.type.length],
                                num_cols=12, num_rows=8,
                                owner=owner,
                            ),
                            flush=True,
                        )

                    for _, row in _df.iterrows():
                        library_id = row.get("library_id")
                        if pd.isna(library_id):
                            continue

                        library = session.get_one(Q.library.select(id=int(library_id)))

                        # Mark as failed if pool == "x"; in an open QC prep it marks the library QC-failed
                        # (prefilling Fail on completion), and re-uploading without the 'x' takes the mark back
                        pool_val = row.get("pool")
                        pool_val = str(pool_val).strip().lower() if pd.notna(pool_val) else ""
                        if form.lab_prep.is_qc:
                            if form.lab_prep.status == C.PrepStatus.PREPARING:
                                if pool_val == "x" and library.status == C.LibraryStatus.QC_PENDING:
                                    library.status = C.LibraryStatus.QC_FAILED
                                    session.save(library)
                                elif pool_val != "x" and library.status == C.LibraryStatus.QC_FAILED:
                                    library.status = C.LibraryStatus.QC_PENDING
                                    session.save(library)
                        elif pool_val == "x":
                            library.status = C.LibraryStatus.FAILED
                            session.save(library)

                        # Update qubit concentration
                        lib_conc = row.get("lib_conc_ng_ul")
                        if pd.notna(lib_conc):
                            library.qubit_concentration = float(lib_conc)
                            session.save(library)

                        # Add library to plate well
                        plate_well = row.get("plate_well")
                        if pd.notna(plate_well) and (plate_well := str(plate_well).strip()):
                            well_idx = plate.get_well_idx(plate_well)
                            plate.sample_links.append(
                                models.links.SamplePlateLink(
                                    plate_id=plate.id,
                                    well_idx=well_idx,
                                    library_id=int(library_id),
                                )
                            )

                    form.lab_prep.plates.append(plate)

                if (prep_file := form.lab_prep.prep_file) is not None:
                    prep_file.uuid = hash
                    prep_file.extension = f".{ext}"
                    prep_file.size_bytes = size_bytes
                    prep_file.timestamp_utc = datetime.now(timezone.utc)
                    session.save(prep_file)
                else:
                    new_file = Q.media_file.create(
                        name=f"{form.lab_prep.name}_prep",
                        type=C.MediaFileType.LIBRARY_PREP_FILE,
                        extension=f".{ext}",
                        uploader_id=current_user.id,
                        size_bytes=size_bytes,
                        uuid=hash,
                        lab_prep_id=form.lab_prep.id,
                    )
                    session.save(new_file)

                session.save(form.lab_prep)

            # written last, so a failing database change leaves no file behind
            session.flush()
            os.makedirs(os.path.join(media_folder, file_dir), exist_ok=True)
            with open(filepath, "wb") as f:
                f.write(form.spreadsheet.file_bytes)

            return responses.htmx_response(
                redirect=responses.url_for("lab_prep_page", lab_prep_id=form.lab_prep.id),
                flash=responses.flash("Table saved!", "success"),
            )
        return route