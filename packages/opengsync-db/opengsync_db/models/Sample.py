from typing import TYPE_CHECKING, ClassVar, Any
from datetime import datetime
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.mutable import MutableDict

from ..categories import SampleStatus, AttributeType
from ..core.EnumColumn import EnumColumn
from .. import localize
from .Base import Base
from . import links
from .. import models

if TYPE_CHECKING:
    from .Project import Project
    from .User import User
    from .SeqRequest import SeqRequest
    from .MediaFile import MediaFile
    from .Organism import Organism


@dataclass
class SampleAttribute:
    name: str
    type_id: int
    value: Any

    MAX_NAME_LENGTH: ClassVar[int] = 64

    @property
    def type(self) -> AttributeType:
        return AttributeType.get(self.type_id)
    
    @staticmethod
    def from_dict(d: dict[str, dict[str, Any]]) -> list["SampleAttribute"]:
        attributes = []
        for name, attr in d.items():
            type_id = attr["type_id"]
            value = attr["value"]
            attributes.append(SampleAttribute(name=name, type_id=type_id, value=value))
        return attributes
        

class Sample(Base):
    __tablename__ = "sample"
    
    id: Mapped[int] = mapped_column(sa.Integer, default=None, primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(64), nullable=False, index=True)
    status: Mapped[SampleStatus | None] = mapped_column(EnumColumn[SampleStatus](SampleStatus), nullable=True, name="status_id", key="status", active_history=True)

    qubit_concentration: Mapped[float | None] = mapped_column(sa.Float, nullable=True, default=None)
    avg_fragment_size: Mapped[int | None] = mapped_column(sa.Integer, nullable=True, default=None)
    timestamp_stored_utc: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True, default=None)

    project_id: Mapped[int] = mapped_column(sa.ForeignKey("project.id"), nullable=False)
    project: Mapped["Project"] = relationship("Project", back_populates="samples", lazy="select")

    # The organism the sample is analysed against; an organism with samples can only be merged away, not deleted
    organism_id: Mapped[int] = mapped_column(sa.ForeignKey("organism.id", ondelete="RESTRICT"), nullable=False, index=True)
    organism: Mapped["Organism"] = relationship("Organism", back_populates="samples", lazy="select")

    ba_report_id: Mapped[int | None] = mapped_column(sa.ForeignKey("media_file.id", ondelete="SET NULL"), nullable=True, default=None)
    ba_report: Mapped["MediaFile | None"] = relationship("MediaFile", lazy="select")
    
    plate_links: Mapped[list[links.SamplePlateLink]] = relationship("SamplePlateLink", back_populates="sample", lazy="select")

    seq_requests: Mapped[list["SeqRequest"]] = relationship(
        "SeqRequest", back_populates="samples", lazy="select",
        # Distinct (seq_request, sample) pairs: a sample with several libraries in a request is listed once.
        secondary=lambda: sa.select(models.Library.seq_request_id, links.SampleLibraryLink.sample_id)
            .join(links.SampleLibraryLink, links.SampleLibraryLink.library_id == models.Library.id)
            .distinct().subquery(),
        viewonly=True
    )

    owner_id: Mapped[int] = mapped_column(sa.ForeignKey("lims_user.id"), nullable=False)
    owner: Mapped["User"] = relationship("User", back_populates="samples", lazy="select")

    library_links: Mapped[list["links.SampleLibraryLink"]] = relationship(
        "SampleLibraryLink", back_populates="sample", lazy="select",
        cascade="all, delete-orphan", order_by=links.SampleLibraryLink.library_id
    )

    _attributes: Mapped[dict | None] = mapped_column(MutableDict.as_mutable(JSONB), nullable=True, default=None, name="attributes")

    @hybrid_property
    def num_libraries(self) -> int:  # type: ignore[override]
        if self._num_libraries is not None:
            return self._num_libraries
        
        if "library_links" not in orm.attributes.instance_state(self).unloaded:
            return len(self.library_links)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_libraries' attribute.")
        
        if self._is_async_context():
            raise RuntimeError(
                "_num_libraries was not populated via with_expression. "
                "Use orm.with_expression(Sample._num_libraries, Sample.num_libraries.expression) "
                "in your query options."
            )
        
        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.library.select(sample_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_libraries.expression
    def num_libraries(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Library import Library
        return sa.select(
            sa.func.count(Library.id)
        ).where(
            *Q.library.where_clauses(sample_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_libraries: Mapped[int | None] = orm.query_expression()

    @property
    def timestamp_stored_str(self) -> str:
        return localize(self.timestamp_stored_utc).strftime("%Y-%m-%d %H:%M:%S") if self.timestamp_stored_utc is not None else ""

    def __str__(self):
        return f"Sample(id: {self.id}, name:{self.name})"
    
    def __repr__(self):
        return self.__str__()

    def search_value(self) -> int:
        return self.id
    
    def search_name(self) -> str:
        return self.name
    
    def search_description(self) -> str:
        return self.project.title
    
    def is_editable(self) -> bool:
        if self.status is None:
            return False
        return self.status == SampleStatus.DRAFT

    @property
    def attributes(self) -> list[SampleAttribute]:
        if self._attributes is None:
            return []
        return SampleAttribute.from_dict(self._attributes)
    
    def set_attribute(self, key: str, value: Any, type: AttributeType):
        if self._attributes is None:
            self._attributes = {}
        self._attributes[key] = {"type_id": type.id, "value": value}

    def update_attribute(self, key: str, value: Any):
        if self._attributes is None or key not in self._attributes:
            raise KeyError(f"Attribute '{key}' does not exist.")
        self._attributes[key]["value"] = value

    def get_attribute(self, key: str) -> SampleAttribute | None:
        if self._attributes is None or (attr := self._attributes.get(key)) is None:
            return None
        return SampleAttribute(name=key, type_id=attr["type_id"], value=attr["value"])
    
    def delete_sample_attribute(self, key: str):
        if self._attributes is None or key not in self._attributes:
            raise KeyError(f"Attribute '{key}' does not exist.")
        del self._attributes[key]

    __table_args__ = (
        sa.Index(
            "trgm_sample_name_idx",
            sa.text("lower(name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
        sa.Index(
            "trgm_sample_name_compact_idx",
            sa.text("regexp_replace(lower(name), '[^a-z0-9]+', '', 'g') gin_trgm_ops"),
            postgresql_using="gin",
        ),
    )
