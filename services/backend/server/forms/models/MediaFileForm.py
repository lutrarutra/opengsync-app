import os
from typing import Literal

from fastapi import Depends, Response, Query
from sqlalchemy import orm

from opengsync_db import queries as Q, SyncSession, models, categories as C

from ...core import responses, dependencies, exceptions as exc, config
from ...components import inputs
from ..HTMXForm import HTMXForm, RouteFunc, FormFunc, htmx_route


class MediaFileForm(HTMXForm):
    template_path = "forms/file-upload.html"
    MAX_SIZE_MBYTES: int = 5
    # Types a customer may upload; the others are produced by the facility (QC reports, pooling tables, ...)
    CUSTOMER_FILE_TYPES = (C.MediaFileType.CUSTOM, C.MediaFileType.SEQ_AUTH_FORM, C.MediaFileType.BIOANALYZER_REPORT)

    file_type = inputs.selectable.SelectableInputField(
        "File Type", options=C.MediaFileType.as_selectable(), description="Select the type of file you are uploading.",
    )
    comment = inputs.string.TextAreaInputField(
        "Comment", max_length=4096, required=False, description="Provide a brief description of the file.",
    )
    file = inputs.file.FileInputField("File", max_size_mb=MAX_SIZE_MBYTES, allowed_extensions=["tsv", "xlsx", "csv", "pdf", "png", "jpg", "jpeg"])

    def __init__(
        self,
        form_type: Literal["create", "edit"],
        file: models.MediaFile | None = None,
        seq_request_id: int | None = None,
        experiment_id: int | None = None,
        lab_prep_id: int | None = None,
    ) -> None:
        super().__init__()
        self.media_file = file
        self.form_type = form_type
        self.seq_request_id = seq_request_id
        self.experiment_id = experiment_id
        self.lab_prep_id = lab_prep_id

        if self.form_type == "create" and self.media_file is not None:
            raise ValueError("file must be None when form_type is 'create'")
        if self.form_type == "edit" and self.media_file is None:
            raise ValueError("file must be provided when form_type is 'edit'")

        self.post_url = responses.url_for("MediaFileForm.Upload")
        if self.seq_request_id is not None:
            self.post_url = self.post_url.include_query_params(seq_request_id=self.seq_request_id)
        if self.experiment_id is not None:
            self.post_url = self.post_url.include_query_params(experiment_id=self.experiment_id)
        if self.lab_prep_id is not None:
            self.post_url = self.post_url.include_query_params(lab_prep_id=self.lab_prep_id)

    @staticmethod
    def check_permissions(
        session: SyncSession,
        current_user: models.User,
        seq_request_id: int | None = None,
        experiment_id: int | None = None,
        lab_prep_id: int | None = None,
        file_type: C.MediaFileType | None = None,
    ):
        if seq_request_id is None and experiment_id is None and lab_prep_id is None:
            raise exc.BadRequestException(
                "At least one of seq_request_id, experiment_id, or lab_prep_id must be provided."
            )
        if seq_request_id is not None:
            # Customers add files at any status, e.g. to add information after submitting,
            # but the signed authorization form can only be replaced while they can edit the request.
            required = C.AccessLevel.WRITE if file_type == C.MediaFileType.SEQ_AUTH_FORM else C.AccessLevel.READ
            if session.get_access_level(Q.seq_request.permissions(seq_request_id=seq_request_id, user_id=current_user.id)) < required:
                raise exc.NoPermissionsException("You do not have permission to upload this file to this sequencing request.")

        if experiment_id is not None or lab_prep_id is not None:
            if not current_user.is_insider:
                raise exc.NoPermissionsException("You do not have permission to upload files to this resource.")

    @classmethod
    def Init(cls, form_type: Literal["create", "edit"]) -> FormFunc:
        def dependency(
            seq_request_id: int | None = None,
            experiment_id: int | None = None,
            lab_prep_id: int | None = None,
            session: SyncSession = Depends(dependencies.db_session),
            type: C.MediaFileType | None = Depends(dependencies.parse_enum_id(enum_type=C.MediaFileType, query_param="type")),
            current_user: models.User = Depends(dependencies.require_user),
        ) -> "MediaFileForm":
            MediaFileForm.check_permissions(
                session=session,
                current_user=current_user,
                seq_request_id=seq_request_id,
                experiment_id=experiment_id,
                lab_prep_id=lab_prep_id,
                file_type=type,
            )

            form = MediaFileForm(
                form_type=form_type,
                seq_request_id=seq_request_id,
                experiment_id=experiment_id,
                lab_prep_id=lab_prep_id,
            )
            if not current_user.is_insider:
                form.file_type.set_options([(t.id, t.label) for t in MediaFileForm.CUSTOMER_FILE_TYPES])
            form.file_type.data = type.id if type is not None else None
            return form

        return dependency

    @htmx_route("GET", "/upload", name="Upload")
    def RenderUpload(cls) -> RouteFunc:
        def route(
            form: "MediaFileForm" = Depends(MediaFileForm.Init(form_type="create")),
        ):
            return form.make_response()
        return route

    @htmx_route("POST", "/upload", name="Upload")
    def Upload(cls) -> RouteFunc:
        def submit(
            form: MediaFileForm = Depends(MediaFileForm.Validate(form_type="create")),
            session: SyncSession = Depends(dependencies.db_session),
            current_user: models.User = Depends(dependencies.require_user),
            seq_request_id: int | None = Query(None),
            experiment_id: int | None = Query(None),
            lab_prep_id: int | None = Query(None),
        ) -> Response:
            if seq_request_id is not None:
                redirect = responses.url_for("seq_request_page", seq_request_id=seq_request_id).include_query_params(tab="seq_request-files-tab")
            elif experiment_id is not None:
                redirect = responses.url_for("experiment_page", experiment_id=experiment_id)
            elif lab_prep_id is not None:
                redirect = responses.url_for("lab_prep_page", lab_prep_id=lab_prep_id)
            else:
                raise exc.BadRequestException("At least one of seq_request_id, experiment_id, or lab_prep_id must be provided.")

            if not form.file.data.filename:
                raise exc.BadRequestException("No file was uploaded.")

            try:
                file_type = C.MediaFileType.get(int(str(form.file_type.data)))
            except (ValueError, TypeError):
                raise exc.BadRequestException("Invalid file type.")

            if not current_user.is_insider and file_type not in MediaFileForm.CUSTOMER_FILE_TYPES:
                form.file_type.errors.append("You cannot upload files of this type.")
                raise exc.FormValidationException(form)

            extension = os.path.splitext(form.file.data.filename)[1].lower().lstrip(".")
            if file_type.extensions and extension not in file_type.extensions:
                form.file.errors.append(
                    f"A {file_type.label} must be a {', '.join('.' + ext for ext in file_type.extensions)} file."
                )
                raise exc.FormValidationException(form)

            MediaFileForm.check_permissions(
                session=session,
                current_user=current_user,
                seq_request_id=seq_request_id,
                experiment_id=experiment_id,
                lab_prep_id=lab_prep_id,
                file_type=file_type,
            )

            if file_type == C.MediaFileType.SEQ_AUTH_FORM:
                if form.seq_request_id is None:
                    raise exc.BadRequestException("Sequencing authorization form cannot be submitted from this context.")

                seq_request = session.get_one(Q.seq_request.select(id=seq_request_id), options=[orm.joinedload(models.SeqRequest.seq_auth_form_file)])
                if seq_request.seq_auth_form_file is not None:
                    seq_request.seq_auth_form_file.type = C.MediaFileType.CUSTOM

            filename, extension = os.path.splitext(form.file.data.filename)
            media_file = session.save(Q.media_file.create(
                name=filename,
                extension=extension,
                size_bytes=form.file.data.size,
                type=file_type,
                uploader_id=current_user.id,
                seq_request_id=seq_request_id,
                experiment_id=experiment_id,
                lab_prep_id=lab_prep_id,
            ), flush=True)  # database errors surface before the file is written
            if comment := (form.comment.data or "").strip():
                session.save(Q.comment.create(
                    text=comment,
                    author=current_user,
                    file=media_file,
                    seq_request_id=seq_request_id,
                    experiment_id=experiment_id,
                    lab_prep_id=lab_prep_id,
                ))
            form.file.save(media_file)
            return responses.htmx_response(redirect=redirect, flash=responses.flash("File uploaded successfully!", "success"))
        return submit



    
