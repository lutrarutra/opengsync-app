import re
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .. import localize
from .Base import Base
from ..core.EnumColumn import EnumColumn
from ..categories import SeqRequestStatus, ReadType, DataDeliveryMode, SubmissionType, MediaFileType, LibraryType, MUXType, BarcodeOrientation, SubmissionLayoutType
from . import links
from .. import models

if TYPE_CHECKING:
    from .Library import Library
    from .User import User
    from .Contact import Contact
    from .Pool import Pool
    from .MediaFile import MediaFile
    from .Comment import Comment
    from .ChecklistLog import ChecklistLog
    from .Sample import Sample
    from .Event import Event
    from .Group import Group
    from .DataPath import DataPath
    from .Project import Project
    from .SampleSubmissionLayout import SampleSubmissionLayout, DeliverableKind


class SeqRequest(Base):
    __tablename__ = "seq_request"
    id: Mapped[int] = mapped_column(sa.Integer, default=None, primary_key=True)

    name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(sa.String(1024), nullable=True)
    special_requirements: Mapped[str | None] = mapped_column(sa.String(1024), nullable=True)
    billing_code: Mapped[str | None] = mapped_column(sa.String(256), nullable=True)
    authorized_cost_cap: Mapped[Decimal | None] = mapped_column(sa.Numeric(12, 2), sa.CheckConstraint("authorized_cost_cap >= 0", name="ck_seq_request_authorized_cost_cap_non_negative"), nullable=True, default=None)
    """Cost authorized on the sequencing authorization form, entered on review (0 if the form names none)."""
    
    data_delivery_mode: Mapped[DataDeliveryMode] = mapped_column(EnumColumn[DataDeliveryMode](DataDeliveryMode), nullable=False, name="data_delivery_mode_id", key="data_delivery_mode")
    read_type: Mapped[ReadType] = mapped_column(EnumColumn[ReadType](ReadType), nullable=False, name="read_type_id", key="read_type")
    route_override: Mapped[str | None] = mapped_column(sa.String(32), nullable=True, default=None)
    """Route id pinned by staff (opengsync_db.transitions.routes); NULL means inferred."""
    submission_type: Mapped[SubmissionType] = mapped_column(EnumColumn[SubmissionType](SubmissionType), nullable=False, name="submission_type_id", key="submission_type")
    status: Mapped[SeqRequestStatus] = mapped_column(EnumColumn[SeqRequestStatus](SeqRequestStatus), nullable=False, default=SeqRequestStatus.DRAFT.id, name="status_id", key="status", active_history=True)
    submission_layout_type: Mapped[SubmissionLayoutType | None] = mapped_column(EnumColumn[SubmissionLayoutType](SubmissionLayoutType), nullable=True, default=None, name="submission_layout_type_id", key="submission_layout_type")

    timestamp_submitted_utc: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True, default=None)
    timestamp_finished_utc: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True, default=None)

    read_length: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    num_lanes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)

    pi_contact_id: Mapped[int | None] = mapped_column(sa.ForeignKey("contact.id"), nullable=True)
    pi_contact: Mapped["Contact | None"] = relationship("Contact", lazy="select", foreign_keys=[pi_contact_id], cascade="save-update, merge")

    organization_contact_id: Mapped[int] = mapped_column(sa.ForeignKey("contact.id"), nullable=False)
    organization_contact: Mapped["Contact"] = relationship("Contact", lazy="select", foreign_keys=[organization_contact_id], cascade="save-update, merge")

    requestor_id: Mapped[int] = mapped_column(sa.ForeignKey("lims_user.id"), nullable=False)
    requestor: Mapped["User"] = relationship("User", back_populates="requests", lazy="select", foreign_keys=[requestor_id])

    group_id: Mapped[int | None] = mapped_column(sa.ForeignKey("group.id"), nullable=True)
    group: Mapped["Group | None"] = relationship("Group", back_populates="seq_requests", lazy="select", foreign_keys=[group_id], cascade="save-update, merge")

    bioinformatician_contact_id: Mapped[int | None] = mapped_column(sa.ForeignKey("contact.id"), nullable=True)
    bioinformatician_contact: Mapped["Contact | None"] = relationship("Contact", lazy="select", foreign_keys=[bioinformatician_contact_id], cascade="save-update, merge")
    
    contact_person_id: Mapped[int] = mapped_column(sa.ForeignKey("contact.id"), nullable=False)
    contact_person: Mapped["Contact"] = relationship("Contact", lazy="select", foreign_keys=[contact_person_id], cascade="save-update, merge")

    billing_contact_id: Mapped[int] = mapped_column(sa.ForeignKey("contact.id"), nullable=False)
    billing_contact: Mapped["Contact"] = relationship("Contact", lazy="select", foreign_keys=[billing_contact_id], cascade="save-update, merge")

    seq_auth_form_file: Mapped["MediaFile | None"] = relationship(
        "MediaFile", lazy="select", viewonly=True, uselist=False,
        primaryjoin=f"and_(SeqRequest.id == MediaFile.seq_request_id, MediaFile.type == {MediaFileType.SEQ_AUTH_FORM.id})",
    )

    sample_submission_event_id: Mapped[int | None] = mapped_column(sa.ForeignKey("event.id"), nullable=True)
    sample_submission_event: Mapped["Event | None"] = relationship("Event", lazy="select", foreign_keys=[sample_submission_event_id], back_populates="seq_request", cascade="save-update, merge, delete")

    libraries: Mapped[list["Library"]] = relationship("Library", back_populates="seq_request", lazy="select", cascade="all, delete-orphan")
    pools: Mapped[list["Pool"]] = relationship("Pool", back_populates="seq_request", lazy="select",)
    media_files: Mapped[list["MediaFile"]] = relationship("MediaFile", lazy="select", cascade="all, delete-orphan")
    comments: Mapped[list["Comment"]] = relationship("Comment", lazy="select", cascade="all, delete-orphan", order_by="Comment.timestamp_utc.desc()")
    checklist_logs: Mapped[list["ChecklistLog"]] = relationship("ChecklistLog", lazy="select", cascade="all, delete-orphan", passive_deletes=True, order_by="ChecklistLog.timestamp_utc.desc()")
    submission_layout: Mapped[list["SampleSubmissionLayout"]] = relationship(
        "SampleSubmissionLayout", back_populates="seq_request", lazy="select", cascade="all, delete-orphan", passive_deletes=True,
        order_by="[SampleSubmissionLayout.set_name, SampleSubmissionLayout.position]",
    )
    delivery_email_links: Mapped[list[links.SeqRequestDeliveryEmailLink]] = relationship("SeqRequestDeliveryEmailLink", lazy="select", cascade="all, save-update, delete, merge", back_populates="seq_request")
    samples: Mapped[list["Sample"]] = relationship(
        "Sample", viewonly=True,
        # Distinct (seq_request, sample) pairs: a sample with several libraries in the request is listed once.
        secondary=lambda: sa.select(models.Library.seq_request_id, links.SampleLibraryLink.sample_id)
            .join(links.SampleLibraryLink, links.SampleLibraryLink.library_id == models.Library.id)
            .distinct().subquery(),
    )
    sample_library_links: Mapped[list["links.SampleLibraryLink"]] = relationship(
        "links.SampleLibraryLink", viewonly=True,
        secondary="library",
        primaryjoin="SeqRequest.id == Library.seq_request_id",
    )
    assignees: Mapped[list["User"]] = relationship(
        "User",
        secondary="seq_request_assignee_link",
        back_populates="assigned_seq_requests",
        lazy="select",
    )
    data_paths: Mapped[list["DataPath"]] = relationship("DataPath", back_populates="seq_request", lazy="select")

    review_checklist: Mapped[dict[str, bool] | None] = mapped_column(MutableDict.as_mutable(JSONB), nullable=True, default=None)

    MANUAL_REVIEW_STEPS = (
        "technical_requirements", "check_libraries", "check_multiplexing", "check_overview", "check_contacts",
        "check_comments", "samples_checked", "check_submission_date", "auth_form_checked", "submission_layout_checked",
        "check_share_emails",
    )
    """Review steps checked by hand (stored in `review_checklist`, logged in `checklist_logs`)."""

    def get_submit_checklist(self) -> dict:
        if orm.object_session(self) is None:
            raise orm.exc.DetachedInstanceError("Session must be open for checklist")
        
        samples_added = self.num_samples > 0 and self.num_libraries > 0
        authorization_form_added = self.seq_auth_form_file is not None
        share_emails_added = self.num_delivery_email_links > 0
        is_submittable = self.is_submittable()
        request_submitted = self.status >= SeqRequestStatus.SUBMITTED if samples_added else None
        layout = self.get_submission_layout_status()

        return {
            "samples_added": samples_added,
            "authorization_form_added": authorization_form_added,
            "submission_layout_required": layout["required"],
            "submission_layout_added": layout["complete"] if samples_added else None,
            "share_emails_added": share_emails_added,
            "is_submittable": is_submittable,
            "request_submitted": request_submitted,
        }

    def get_submission_layout_status(self) -> dict:
        """What the submission layout places (samples, libraries or pools) and whether every one of them has a position.

        QC-only requests can hand in samples or libraries; the kind is taken from the saved layout, defaulting to samples.
        """
        if orm.object_session(self) is None:
            raise orm.exc.DetachedInstanceError("Session must be open for submission layout status")

        kind: "DeliverableKind"
        match self.submission_type:
            case SubmissionType.POOLED_LIBRARIES:
                kind = "pool"
            case SubmissionType.UNPOOLED_LIBRARIES:
                kind = "library"
            case SubmissionType.QC_ONLY:
                kind = self.submission_layout[0].kind if self.submission_layout else "sample"
            case _:
                kind = "sample"

        num_deliverables = {"sample": self.num_samples, "library": self.num_libraries, "pool": self.num_pools}[kind]
        num_placed = sum(1 for entry in self.submission_layout if entry.kind == kind)

        return {
            "kind": kind,
            "num_deliverables": num_deliverables,
            "num_placed": num_placed,
            "required": num_deliverables > 1,
            "complete": self.submission_layout_type is not None and num_deliverables > 0 and num_placed >= num_deliverables,
        }

    def get_submission_layout_sets(self) -> dict[str, list["SampleSubmissionLayout"]]:
        """Submission layout grouped by plate/tube set (default set '' first), positions in natural order (2 before 10)."""
        def natural_key(value: str) -> list:
            return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", value)]

        sets: dict[str, list["SampleSubmissionLayout"]] = {}
        for entry in sorted(self.submission_layout, key=lambda e: (natural_key(e.set_name), natural_key(e.position))):
            sets.setdefault(entry.set_name, []).append(entry)
        return sets

    def get_review_checklist(self) -> dict[str, bool]:
        if orm.object_session(self) is None:
            raise orm.exc.DetachedInstanceError("Session must be open for checklist")
        
        checklist = {}
        if self.review_checklist is not None:
            checklist.update(self.review_checklist)

        for step in SeqRequest.MANUAL_REVIEW_STEPS:
            if step not in ("auth_form_checked", "submission_layout_checked"):
                checklist[step] = checklist.get(step, False)
        checklist["check_barcodes"] = self.submission_type not in [SubmissionType.POOLED_LIBRARIES, SubmissionType.UNPOOLED_LIBRARIES] or self.all_indices_validated()
        checklist["index_check"] = None if self.submission_type in [SubmissionType.RAW_SAMPLES, SubmissionType.QC_ONLY] else self.all_indices_validated()
        checklist["check_protocols"] = self.all_library_read_structures_set() if self.submission_type in [SubmissionType.POOLED_LIBRARIES, SubmissionType.UNPOOLED_LIBRARIES] else None
        # Checked only while the authorization form and its cost are on the request
        checklist["auth_form_checked"] = None if self.seq_auth_form_file is None else (
            bool(checklist.get("auth_form_checked")) and self.authorized_cost_cap is not None
        )
        checklist["submission_layout_checked"] = checklist.get("submission_layout_checked", None if not self.submission_layout else False)
        checklist["submission_processed"] = self.status > SeqRequestStatus.SUBMITTED

        return checklist

    def all_library_read_structures_set(self) -> bool:
        """True if every library of the request has a read structure, its own or its protocol's."""
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot check library read structures.")

        from .Library import Library

        return not session.scalar(sa.select(sa.exists().where(
            Library.seq_request_id == self.id,
            Library.read_structure.is_(None),
        )))

    def all_indices_validated(self) -> bool:
        """True if every index of every library in the request is in FORWARD orientation or comes from a kit."""
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot check library indices.")

        from .Library import Library
        from .LibraryIndex import LibraryIndex

        indices = session.query(LibraryIndex).join(LibraryIndex.library).where(Library.seq_request_id == self.id).all()
        return all(index.orientation == BarcodeOrientation.FORWARD or index.is_kit_index() for index in indices)
    
    @property
    def projects(self) -> list["Project"]:
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'projects' attribute.")
        
        from .. import queries as Q
        from .Project import Project

        return session.query(Project).where(
            *Q.project.where_clauses(seq_request_id=self.id)
        ).all()
    
    @hybrid_property
    def num_projects(self) -> int:  # type: ignore[override]
        if self._num_projects is not None:
            return self._num_projects

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot query num_projects.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_projects was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._num_projects, SeqRequest.num_projects.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.project.select(seq_request_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_projects.expression
    def num_projects(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Project import Project

        return sa.select(
            sa.func.count(sa.distinct(Project.id))
        ).where(
            *Q.project.where_clauses(seq_request_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    @hybrid_property
    def num_libraries(self) -> int:  # type: ignore[override]
        if self._num_libraries is not None:
            return self._num_libraries
        
        if "libraries" not in orm.attributes.instance_state(self).unloaded:
            return len(self.libraries)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot query num_libraries.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_libraries was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._num_libraries, SeqRequest.num_libraries.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.library.select(seq_request_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_libraries.expression
    def num_libraries(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Library import Library
        return sa.select(
            sa.func.count(Library.id)
        ).where(
            *Q.library.where_clauses(seq_request_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]
    
    @hybrid_property
    def num_pools(self) -> int:  # type: ignore[override]
        if self._num_pools is not None:
            return self._num_pools

        if "pools" not in orm.attributes.instance_state(self).unloaded:
            return len(self.pools)

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot query num_pools.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_pools was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._num_pools, SeqRequest.num_pools.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.pool.select(seq_request_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_pools.expression
    def num_pools(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Pool import Pool
        return sa.select(
            sa.func.count(Pool.id)
        ).where(
            *Q.pool.where_clauses(seq_request_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]
    
    @hybrid_property
    def num_samples(self) -> int:  # type: ignore[override]
        if self._num_samples is not None:
            return self._num_samples

        if "samples" not in orm.attributes.instance_state(self).unloaded:
            return len(self.samples)

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot query num_samples.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_samples was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._num_samples, SeqRequest.num_samples.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.sample.select(seq_request_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_samples.expression
    def num_samples(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Sample import Sample
        return sa.select(
            sa.func.count(Sample.id)
        ).where(
            *Q.sample.where_clauses(seq_request_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_assignees: Mapped[int | None] = orm.query_expression()

    @hybrid_property
    def num_assignees(self) -> int:  # type: ignore[override]
        if self._num_assignees is not None:
            return self._num_assignees

        if "assignees" not in orm.attributes.instance_state(self).unloaded:
            return len(self.assignees)

        if self._is_async_context():
            raise RuntimeError(
                "_num_assignees was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._num_assignees, SeqRequest.num_assignees.expression) "
                "in your query options."
            )

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot query num_assignees.")

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.user.select(assignees_seq_request_id=self.id).subquery()
        ))  # type: ignore[return-value]

    @num_assignees.expression
    def num_assignees(cls) -> sa.ScalarSelect[int]:
        from .User import User
        from .. import queries as Q
        return sa.select(
            sa.func.count(User.id)
        ).where(
            *Q.user.where_clauses(assignees_seq_request_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]
    
    @hybrid_property
    def num_comments(self) -> int:  # type: ignore[override]
        if self._num_comments is not None:
            return self._num_comments

        if "comments" not in orm.attributes.instance_state(self).unloaded:
            return len(self.comments)

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot query num_comments.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_comments was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._num_comments, SeqRequest.num_comments.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.comment.select(seq_request_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_comments.expression
    def num_comments(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Comment import Comment
        return sa.select(
            sa.func.count(Comment.id)
        ).where(
            *Q.comment.where_clauses(seq_request_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]
    
    @hybrid_property
    def num_files(self) -> int:  # type: ignore[override]
        if self._num_files is not None:
            return self._num_files

        if "files" not in orm.attributes.instance_state(self).unloaded:
            return len(self.media_files)

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot query num_files.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_files was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._num_files, SeqRequest.num_files.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.media_file.select(seq_request_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_files.expression
    def num_files(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .MediaFile import MediaFile
        return sa.select(
            sa.func.count(MediaFile.id)
        ).where(
            *Q.media_file.where_clauses(seq_request_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    @hybrid_property
    def num_data_paths(self) -> int:  # type: ignore[override]
        if self._num_data_paths is not None:
            return self._num_data_paths

        if "data_paths" not in orm.attributes.instance_state(self).unloaded:
            return len(self.data_paths)

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot query num_data_paths.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_data_paths was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._num_data_paths, SeqRequest.num_data_paths.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.data_path.select(seq_request_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_data_paths.expression
    def num_data_paths(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .DataPath import DataPath
        return sa.select(
            sa.func.count(DataPath.id)
        ).where(
            *Q.data_path.where_clauses(seq_request_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _library_types: Mapped[list[int] | None] = orm.query_expression()

    @hybrid_property
    def library_types(self) -> list[LibraryType]:  # type: ignore[override]
        if self._library_types is not None:
            return [LibraryType.get(type_id) for type_id in self._library_types]

        if "libraries" not in orm.attributes.instance_state(self).unloaded:
            types = set()
            for lib in self.libraries:
                types.add(lib.type)
            return sorted(types)

        if self._is_async_context():
            raise RuntimeError(
                "_library_types was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._library_types, SeqRequest.library_types.expression) "
                "in your query options."
            )

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'library_types' attribute.")

        from .. import queries as Q
        from .Library import Library
        result = session.scalar(sa.select(
            sa.func.array_agg(sa.distinct(Library.type))
        ).where(
            *Q.library.where_clauses(seq_request_id=self.id)
        ))
        if result is None:
            return []
        return [LibraryType.get(library_type) for library_type in result]

    @library_types.expression
    def library_types(cls):
        from .. import queries as Q
        from .Library import Library
        return sa.select(
            sa.func.coalesce(
                sa.func.array_agg(sa.distinct(Library.type)),
                sa.cast(sa.text("'{}'"), sa.ARRAY(sa.Integer))
            )
        ).where(
            *Q.library.where_clauses(seq_request_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]
    
    _mux_types: Mapped[list[int] | None] = orm.query_expression()
    _library_type_counts: Mapped[dict[int, int] | None] = orm.query_expression()

    @hybrid_property
    def mux_types(self) -> list[MUXType]:  # type: ignore[override]
        if self._mux_types is not None:
            return [MUXType.get(type_id) for type_id in self._mux_types]

        if "libraries" not in orm.attributes.instance_state(self).unloaded:
            types = set()
            for lib in self.libraries:
                if lib.mux_type is not None:
                    types.add(lib.mux_type)
            return sorted(types)

        if self._is_async_context():
            raise RuntimeError(
                "_mux_types was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._mux_types, SeqRequest.mux_types.expression) "
                "in your query options."
            )

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'mux_types' attribute.")

        from .. import queries as Q
        from .Library import Library
        result = session.scalar(sa.select(
            sa.func.array_agg(sa.distinct(Library.mux_type))
        ).where(
            *Q.library.where_clauses(seq_request_id=self.id),
            Library.mux_type.isnot(None)
        ))
        if result is None:
            return []
        return [MUXType.get(mux_type) for mux_type in result]

    @mux_types.expression
    def mux_types(cls):
        from .. import queries as Q
        from .Library import Library
        return sa.select(
            sa.func.coalesce(
                sa.func.array_agg(sa.distinct(Library.mux_type)),
                sa.cast(sa.text("'{}'"), sa.ARRAY(sa.Integer))
            )
        ).where(
            *Q.library.where_clauses(seq_request_id=cls.id),
            Library.mux_type.isnot(None)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]
    
    @hybrid_property
    def library_type_counts(self) -> dict[LibraryType, int]:  # type: ignore[override]
        counts: dict[LibraryType, int] = {}

        if self._library_type_counts is not None:
            for type_id, count in self._library_type_counts.items():
                counts[LibraryType.get(int(type_id))] = count
            return counts

        if "libraries" not in orm.attributes.instance_state(self).unloaded:
            for lib in self.libraries:
                lib_type = LibraryType.get(lib.type)
                counts[lib_type] = counts.get(lib_type, 0) + 1
            return counts

        if self._is_async_context():
            raise RuntimeError(
                "_library_type_counts was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._library_type_counts, SeqRequest.library_type_counts.expression) "
                "in your query options."
            )
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'library_type_counts' attribute.")
        from .Library import Library
        results = session.query(Library.type, sa.func.count(Library.id)).filter(Library.seq_request_id == self.id).group_by(Library.type).all()
        for library_type, count in results:
            lib_type = LibraryType.get(library_type)
            counts[lib_type] = count
        return counts

    @library_type_counts.expression
    def library_type_counts(cls):
        from .Library import Library

        sr_alias = cls.__table__.alias("sr_inner")

        count_subq = (
            sa.select(
                Library.type.label("type_id"),
                sa.func.count(Library.id).label("cnt"),
            )
            .where(Library.seq_request_id == sr_alias.c.id)
            .group_by(Library.type)
            .lateral("s")
        )

        return (
            sa.select(
                sa.func.coalesce(
                    sa.func.jsonb_object_agg(count_subq.c.type_id, count_subq.c.cnt),
                    sa.cast(sa.text("'{}'"), JSONB),
                )
            )
            .select_from(sr_alias, count_subq)
            .where(sr_alias.c.id == cls.id)
            .correlate(cls)  # type: ignore[arg-type]
            .scalar_subquery()
        )
    
    @hybrid_property
    def num_delivery_email_links(self) -> int:  # type: ignore[override]
        if self._num_delivery_email_links is not None:
            return self._num_delivery_email_links

        if "delivery_email_links" not in orm.attributes.instance_state(self).unloaded:
            return len(self.delivery_email_links)

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot query num_delivery_email_links.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_delivery_email_links was not populated via with_expression. "
                "Use orm.with_expression(SeqRequest._num_delivery_email_links, SeqRequest.num_delivery_email_links.expression) "
                "in your query options."
            )
        
        return session.scalar(sa.select(sa.func.count()).select_from(
            sa.select(links.SeqRequestDeliveryEmailLink).where(
                links.SeqRequestDeliveryEmailLink.seq_request_id == self.id
            ).subquery()
        ))  # type: ignore[return-value]
    
    @num_delivery_email_links.expression
    def num_delivery_email_links(cls) -> sa.ScalarSelect[int]:
        return sa.select(
            sa.func.count(links.SeqRequestDeliveryEmailLink.email)
        ).where(
            links.SeqRequestDeliveryEmailLink.seq_request_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    @property
    def timestamp_submitted(self) -> datetime | None:
        if self.timestamp_submitted_utc is None:
            return None
        return localize(self.timestamp_submitted_utc)
    
    @property
    def timestamp_finished(self) -> datetime | None:
        if self.timestamp_finished_utc is None:
            return None
        return localize(self.timestamp_finished_utc)
    
    def is_indexed(self) -> bool:
        for library in self.libraries:
            if not library.is_indexed:
                return False
            
        return True
    
    def search_value(self) -> int:
        return self.id
    
    def search_name(self) -> str:
        return self.name
    
    def is_editable(self) -> bool:
        return self.status == SeqRequestStatus.DRAFT
    
    def is_authorized(self) -> bool:
        return self.seq_auth_form_file is not None
    
    def is_submittable(self) -> bool:
        return self.status == SeqRequestStatus.DRAFT and self.num_libraries > 0 and self.is_authorized() and self.num_delivery_email_links > 0
    
    def timestamp_submitted_str(self, fmt: str = "%Y-%m-%d %H:%M") -> str:
        if (ts := self.timestamp_submitted) is None:
            return ""
        return ts.strftime(fmt)
    
    def timestamp_finished_str(self, fmt: str = "%Y-%m-%d %H:%M") -> str:
        if (ts := self.timestamp_finished) is None:
            return ""
        return ts.strftime(fmt)
    
    def __str__(self):
        return f"SeqRequest(id: {self.id}, name:{self.name})"
    
    def __repr__(self) -> str:
        return str(self)
    
    @property
    def identifier(self) -> str:
        return f"BSR_{self.id:04d}"
    
    _num_libraries: Mapped[int | None] = orm.query_expression()
    _num_projects: Mapped[int | None] = orm.query_expression()
    _num_pools: Mapped[int | None] = orm.query_expression()
    _num_samples: Mapped[int | None] = orm.query_expression()
    _num_comments: Mapped[int | None] = orm.query_expression()
    _num_files: Mapped[int | None] = orm.query_expression()
    _num_data_paths: Mapped[int | None] = orm.query_expression()
    _num_delivery_email_links: Mapped[int | None] = orm.query_expression()
    
    __table_args__ = (
        sa.Index(
            "trgm_seq_request_name_idx",
            sa.text("lower(name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
    )