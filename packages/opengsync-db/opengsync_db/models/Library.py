from typing import TYPE_CHECKING, Any
from datetime import datetime
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.ext.mutable import MutableDict

from . import links
from ..core.EnumColumn import EnumColumn
from .. import localize
from .Base import Base
from .SeqRequest import SeqRequest
from ..categories import (
    LibraryType, LibraryStatus,
    ServiceType, MUXType, IndexType, BarcodeOrientation
)

if TYPE_CHECKING:
    from .Pool import Pool
    from .User import User
    from .Feature import Feature
    from .SeqQuality import SeqQuality
    from .MediaFile import MediaFile
    from .LibraryIndex import LibraryIndex
    from .LabPrep import LabPrep
    from .Experiment import Experiment
    from .DataPath import DataPath
    from .Protocol import Protocol


@dataclass
class LibraryAdapter:
    name_i7: str
    _name_i5: str | None
    sequences_i7: list[str]
    sequences_i5: list[str | None]

    @property
    def name_i5(self) -> str:
        return self._name_i5 if self._name_i5 is not None else self.name_i7


class Library(Base):
    __tablename__ = "library"

    id: Mapped[int] = mapped_column(sa.Integer, default=None, primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(86), nullable=False)
    sample_name: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    clone_number: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False, default=0)

    type: Mapped[LibraryType] = mapped_column(EnumColumn[LibraryType](LibraryType), nullable=False, name="type_id", key="type")
    status: Mapped[LibraryStatus] = mapped_column(EnumColumn[LibraryStatus](LibraryStatus), nullable=False, name="status_id", key="status", active_history=True)
    service_type: Mapped[ServiceType] = mapped_column(EnumColumn[ServiceType](ServiceType), nullable=False, name="service_type_id", key="service_type")
    mux_type: Mapped[MUXType | None] = mapped_column(EnumColumn[MUXType](MUXType), nullable=True, name="mux_type_id", key="mux_type")
    index_type: Mapped[IndexType | None] = mapped_column(EnumColumn[IndexType](IndexType), nullable=True, name="index_type_id", key="index_type")

    timestamp_stored_utc: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True, default=None)

    nuclei_isolation: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    seq_depth_requested: Mapped[float | None] = mapped_column(sa.Float, nullable=True, default=None)
    avg_fragment_size: Mapped[int | None] = mapped_column(sa.Float, nullable=True, default=None)
    volume: Mapped[float | None] = mapped_column(sa.Float, nullable=True, default=None)
    qubit_concentration: Mapped[float | None] = mapped_column(sa.Float, nullable=True, default=None)

    properties: Mapped[dict | None] = mapped_column(MutableDict.as_mutable(JSONB), nullable=True, default=None)

    ba_report_id: Mapped[int | None] = mapped_column(sa.ForeignKey("media_file.id", ondelete="SET NULL"), nullable=True, default=None)
    ba_report: Mapped["MediaFile | None"] = relationship("MediaFile", lazy="select")

    pool_id: Mapped[int | None] = mapped_column(sa.ForeignKey("pool.id", ondelete="SET NULL"), nullable=True)
    pool: Mapped["Pool | None"] = relationship(
        "Pool", back_populates="libraries", lazy="select", cascade="save-update, merge", foreign_keys=[pool_id],
    )

    experiment_id: Mapped[int | None] = mapped_column(sa.ForeignKey("experiment.id"), nullable=True, default=None)
    experiment: Mapped["Experiment | None"] = relationship("Experiment", lazy="select", back_populates="libraries")

    owner_id: Mapped[int] = mapped_column(sa.ForeignKey("lims_user.id"), nullable=False)
    owner: Mapped["User"] = relationship("User", back_populates="libraries", lazy="select")
    
    seq_request_id: Mapped[int] = mapped_column(sa.ForeignKey("seq_request.id"), nullable=False)
    seq_request: Mapped["SeqRequest"] = relationship("SeqRequest", back_populates="libraries", lazy="select")
    
    lab_prep_id: Mapped[int | None] = mapped_column(sa.ForeignKey("lab_prep.id"), nullable=True)
    lab_prep: Mapped["LabPrep | None"] = relationship("LabPrep", back_populates="libraries", lazy="select")

    protocol_id: Mapped[int | None] = mapped_column(sa.ForeignKey("protocol.id", ondelete="SET NULL"), nullable=True)
    protocol: Mapped["Protocol | None"] = relationship("Protocol", lazy="select")
    _read_structure: Mapped[str | None] = mapped_column(sa.String(256), nullable=True, default=None, name="read_structure")
    """Overrides the protocol's read structure (e.g. for libraries without a known protocol)."""

    original_library_id: Mapped[int | None] = mapped_column(sa.ForeignKey("library.id", ondelete="SET NULL"), nullable=True, default=None)
    original_library: Mapped["Library | None"] = relationship("Library", remote_side=[id], lazy="select")

    sample_links: Mapped[list[links.SampleLibraryLink]] = relationship(
        links.SampleLibraryLink, back_populates="library", lazy="select",
        cascade="all, delete-orphan", order_by=links.SampleLibraryLink.sample_id
    )
    features: Mapped[list["Feature"]] = relationship("Feature", secondary=links.LibraryFeatureLink.__tablename__, lazy="select", cascade="save-update, merge")
    plate_links: Mapped[list["links.SamplePlateLink"]] = relationship("SamplePlateLink", back_populates="library", lazy="select", cascade="all, delete, delete-orphan")
    indices: Mapped[list["LibraryIndex"]] = relationship("LibraryIndex", lazy="select", cascade="all, save-update, merge, delete, delete-orphan")
    read_qualities: Mapped[list["SeqQuality"]] = relationship("SeqQuality", back_populates="library", lazy="select", cascade="all, save-update, merge, delete, delete-orphan", order_by="SeqQuality.lane")
    data_paths: Mapped[list["DataPath"]] = relationship("DataPath", back_populates="library", lazy="select", cascade="all, delete, delete-orphan")
    qc: Mapped[dict[str, Any] | None] = mapped_column(MutableDict.as_mutable(JSONB), nullable=True, default=None)

    @staticmethod
    def make_name(sample_name: str, library_type: LibraryType) -> str:
        return f"{sample_name}_{library_type.identifier}"

    @orm.validates("sample_name", "type")
    def _derive_name(self, key: str, value: Any) -> Any:
        """``name`` is always ``<sample_name>_<type identifier>``: never set it directly.
        Re-assigning an unchanged value keeps the name, so legacy libraries whose name
        breaks the convention are only renamed when their sample name or type changes."""
        if self.name is not None and getattr(self, key) == value:
            return value
        sample_name = value if key == "sample_name" else self.sample_name
        library_type = value if key == "type" else self.type
        if sample_name is not None and library_type is not None:
            self.name = Library.make_name(sample_name, library_type)
        return value

    def set_qc(self, qc: dict[str, Any]) -> None:
        if self.qc is None:
            self.qc = {}
        self.qc.update(qc)

    def delete_qc(self, keys: list[str]) -> None:
        if self.qc is None:
            raise KeyError(keys[0])

        missing_key = next((key for key in keys if key not in self.qc), None)
        if missing_key is not None:
            raise KeyError(missing_key)

        for key in keys:
            del self.qc[key]

        if not self.qc:
            self.qc = None

    def get_num_sequenced_reads(self) -> int:
        if orm.object_session(self) is None:
            raise orm.exc.DetachedInstanceError("Session must be open")
        total_reads = 0
        for rq in self.read_qualities:
            total_reads += rq.num_reads
        return total_reads

    @hybrid_property
    def read_structure(self) -> str | None:  # type: ignore[override]
        """The library's own read structure, else its protocol's."""
        if self._read_structure is not None:
            return self._read_structure
        if self.protocol_id is None:
            return None
        if "protocol" in orm.attributes.instance_state(self).unloaded:
            if orm.object_session(self) is None:
                raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'read_structure' attribute.")
            if self._is_async_context():
                raise RuntimeError("Library.protocol must be loaded (e.g. selectinload) to read 'read_structure' in async context.")
        return self.protocol.read_structure if self.protocol is not None else None

    @read_structure.setter
    def read_structure(self, value: str | None) -> None:  # type: ignore[override]
        self._read_structure = value

    @read_structure.expression
    def read_structure(cls) -> sa.ColumnElement[str | None]:
        from .Protocol import Protocol
        return sa.func.coalesce(
            cls._read_structure,
            sa.select(Protocol.read_structure).where(Protocol.id == cls.protocol_id).correlate(cls).scalar_subquery(),  # type: ignore[arg-type]
        )

    @hybrid_property
    def num_samples(self) -> int:  # type: ignore[override]
        if self._num_samples is not None:
            return self._num_samples

        if "sample_links" not in orm.attributes.instance_state(self).unloaded:
            return len(self.sample_links)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_samples' attribute.")
        
        if self._is_async_context():
            raise RuntimeError(
                "_num_samples was not populated via with_expression. "
                "Use orm.with_expression(Library._num_samples, Library.num_samples.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.sample.select(library_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_samples.expression
    def num_samples(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Sample import Sample
        return sa.select(
            sa.func.count(Sample.id)
        ).where(
            *Q.sample.where_clauses(library_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_samples: Mapped[int | None] = orm.query_expression()

    @hybrid_property
    def num_features(self) -> int:  # type: ignore[override]
        if self._num_features is not None:
            return self._num_features

        if "features" not in orm.attributes.instance_state(self).unloaded:
            return len(self.features)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_features' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_features was not populated via with_expression. "
                "Use orm.with_expression(Library._num_features, Library.num_features.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.feature.select(library_id=self.id).subquery()
        ))  # type: ignore[return-value]

    @num_features.expression
    def num_features(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Feature import Feature
        return sa.select(
            sa.func.count(Feature.id)
        ).where(
            *Q.feature.where_clauses(library_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_features: Mapped[int | None] = orm.query_expression()

    @hybrid_property
    def num_data_paths(self) -> int:  # type: ignore[override]
        if self._num_data_paths is not None:
            return self._num_data_paths

        if "data_paths" not in orm.attributes.instance_state(self).unloaded:
            return len(self.data_paths)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_data_paths' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_data_paths was not populated via with_expression. "
                "Use orm.with_expression(Library._num_data_paths, Library.num_data_paths.expression) "
                "in your query options."
            )

        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.data_path.select(library_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_data_paths.expression
    def num_data_paths(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .DataPath import DataPath
        return sa.select(
            sa.func.count(DataPath.id)
        ).where(
            *Q.data_path.where_clauses(library_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_data_paths: Mapped[int | None] = orm.query_expression()

    @property
    def qubit_concentration_str(self) -> str:
        if (q := self.qubit_concentration) is None:
            return ""
        return f"{q:.2f}"
    
    @property
    def molarity(self) -> float | None:
        if not self.avg_fragment_size or self.qubit_concentration is None:
            return None
        return self.qubit_concentration / (self.avg_fragment_size * 660) * 1_000_000
    
    @property
    def molarity_str(self) -> str:
        if (m := self.molarity) is None:
            return ""
        return f"{m:.2f}"
    
    @property
    def timestamp_stored_str(self) -> str:
        return localize(self.timestamp_stored_utc).strftime("%Y-%m-%d %H:%M:%S") if self.timestamp_stored_utc is not None else ""
    
    @hybrid_property
    def is_multiplexed(self) -> bool:  # type: ignore[override]
        if self._is_multiplexed is not None:
            return self._is_multiplexed
        return self.mux_type is not None

    @is_multiplexed.expression
    def is_multiplexed(cls) -> sa.ColumnElement[bool]:
        return cls.mux_type.isnot(None)  # type: ignore[union-attr]

    _is_multiplexed: Mapped[bool | None] = orm.query_expression()

    @hybrid_property
    def is_editable(self) -> bool:  # type: ignore[override]
        if self._is_editable is not None:
            return self._is_editable
        return self.status == LibraryStatus.DRAFT

    @is_editable.expression
    def is_editable(cls) -> sa.ColumnElement[bool]:
        return cls.status == LibraryStatus.DRAFT  # type: ignore[return-value]

    _is_editable: Mapped[bool | None] = orm.query_expression()

    @hybrid_property
    def is_indexed(self) -> bool:  # type: ignore[override]
        if self._is_indexed is not None:
            return self._is_indexed

        if "indices" not in orm.attributes.instance_state(self).unloaded:
            return len(self.indices) > 0

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'is_indexed' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_is_indexed was not populated via with_expression. "
                "Use orm.with_expression(Library._is_indexed, Library.is_indexed.expression) "
                "in your query options."
            )

        from .. import queries as Q
        result = session.scalar(sa.select(sa.func.count()).select_from(
            Q.library_index.select(library_id=self.id).subquery()
        ))
        return result is not None and result > 0

    @is_indexed.expression
    def is_indexed(cls) -> sa.ScalarSelect[bool]:
        from .LibraryIndex import LibraryIndex
        return sa.select(
            sa.func.count(LibraryIndex.id) > 0
        ).where(
            LibraryIndex.library_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _is_indexed: Mapped[bool | None] = orm.query_expression()

    @hybrid_property
    def is_pooled(self) -> bool:  # type: ignore[override]
        if self._is_pooled is not None:
            return self._is_pooled
        return self.status == LibraryStatus.POOLED

    @is_pooled.expression
    def is_pooled(cls) -> sa.ColumnElement[bool]:
        return cls.status == LibraryStatus.POOLED  # type: ignore[return-value]

    _is_pooled: Mapped[bool | None] = orm.query_expression()

    @hybrid_property
    def barcode_orientation(self) -> BarcodeOrientation | None:  # type: ignore[override]
        """Lowest orientation among the library's indices (None if no index has one); sort key for library tables."""
        orientations = [index.orientation for index in self.indices if index.orientation is not None]
        return min(orientations, key=lambda o: o.id) if orientations else None

    @barcode_orientation.expression
    def barcode_orientation(cls) -> sa.ScalarSelect[int | None]:
        from .LibraryIndex import LibraryIndex
        return sa.select(
            sa.func.min(LibraryIndex.orientation)
        ).where(
            LibraryIndex.library_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]
    
    def __str__(self) -> str:
        return f"Library(id: {self.id}, name: {self.name}, type: {self.type})"
    
    def __repr__(self) -> str:
        return str(self)
    
    def adapters_i7(self) -> dict[tuple[int, str], list[str]]:
        adapters = {}
        for index in self.indices:
            idx = (index.index_kit_i7_id, index.name_i7)
            if idx not in adapters:
                adapters[idx] = []
            adapters[idx].append(index.sequence_i7)
        return adapters
    
    def adapters_i5(self) -> dict[tuple[int, str], list[str]]:
        adapters = {}
        for index in self.indices:
            if index.sequence_i5 is None:
                continue
            idx = (index.index_kit_i5_id, index.name_i5)
            if idx not in adapters:
                adapters[idx] = []
            adapters[idx].append(index.sequence_i5)
        return adapters

    def sequences_i7_str(self, sep: str = ", ") -> str:
        i7s = []
        for index in self.indices:
            if index.sequence_i7:
                i7s.append(index.sequence_i7)

        return sep.join(i7s)
    
    def sequences_i5_str(self, sep: str = ", ") -> str:
        i5s = []
        for index in self.indices:
            if index.sequence_i5:
                i5s.append(index.sequence_i5)

        return sep.join(i5s)
    
    def names_i7_str(self, sep: str = ", ") -> str:
        i7s = []
        for index in self.indices:
            if index.name_i7:
                i7s.append(index.name_i7)

        return sep.join(i7s)
    
    def names_i5_str(self, sep: str = ", ") -> str:
        i5s = []
        for index in self.indices:
            if index.name_i5:
                i5s.append(index.name_i5)

        return sep.join(i5s)
    
    def search_value(self) -> int:
        return self.id
    
    def search_name(self) -> str:
        return self.name

    def is_mux_library(self) -> bool:
        if self.mux_type is None:
            return False
        
        if self.type in [
            LibraryType.TENX_SC_GEX_FLEX,
            LibraryType.TENX_MUX_OLIGO,
        ]:
            return True
        
        if self.mux_type == MUXType.TENX_ON_CHIP and self.type in [
            LibraryType.TENX_SC_GEX_3PRIME,
            LibraryType.TENX_SC_GEX_5PRIME,
        ]:
            return True
        
        if self.mux_type == MUXType.PARSE_WELLS and self.type in [
            LibraryType.PARSE_SC_GEX,
        ]:
            return True

        if self.mux_type == MUXType.TENX_ABC_HASH and self.type in [
            LibraryType.TENX_ANTIBODY_CAPTURE,
        ]:
            return True
        
        return False
    
    __table_args__ = (
        sa.Index(
            "trgm_library_name_idx",
            sa.text("lower(name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
        sa.Index(
            "trgm_library_sample_name_idx",
            sa.text("lower(sample_name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
        sa.Index(
            "trgm_library_name_compact_idx",
            sa.text("regexp_replace(lower(name), '[^a-z0-9]+', '', 'g') gin_trgm_ops"),
            postgresql_using="gin",
        ),
        sa.Index(
            "trgm_library_sample_name_compact_idx",
            sa.text("regexp_replace(lower(sample_name), '[^a-z0-9]+', '', 'g') gin_trgm_ops"),
            postgresql_using="gin",
        ),
        # A library is in an experiment only through its pool: the pool must be in the same experiment
        # (MATCH SIMPLE, so it is only checked when both columns are set; pool (un)linking cascades)...
        sa.ForeignKeyConstraint(
            ["pool_id", "experiment_id"], ["pool.id", "pool.experiment_id"],
            name="fk_library_pool_experiment", onupdate="CASCADE",
        ),
        # ...and an unpooled library is in no experiment.
        sa.CheckConstraint("experiment_id IS NULL OR pool_id IS NOT NULL", name="ck_library_experiment_requires_pool"),
    )