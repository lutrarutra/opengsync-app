from typing import TYPE_CHECKING, Optional

import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from opengsync_db.categories import LabChecklistType, PrepStatus, MediaFileType, ServiceType, MUXType, LibraryStatus, LibraryType, SampleStatus

from .Base import Base
from opengsync_db.core.EnumColumn import EnumColumn

if TYPE_CHECKING:
    from .User import User
    from .Library import Library
    from .Plate import Plate
    from .MediaFile import MediaFile
    from .Pool import Pool
    from .Comment import Comment


class LabPrep(Base):
    __tablename__ = "lab_prep"

    id: Mapped[int] = mapped_column(sa.Integer, default=None, primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(32), nullable=False, index=True)
    prep_number: Mapped[int] = mapped_column(sa.Integer, nullable=False)

    checklist_type: Mapped[LabChecklistType] = mapped_column(EnumColumn[LabChecklistType](LabChecklistType), nullable=False, name="checklist_type_id", key="checklist_type")
    status: Mapped[PrepStatus] = mapped_column(EnumColumn[PrepStatus](PrepStatus), nullable=False, default=0, name="status_id", key="status", active_history=True)
    service_type: Mapped[ServiceType] = mapped_column(EnumColumn[ServiceType](ServiceType), nullable=False, name="service_type_id", key="service_type")

    creator_id: Mapped[int] = mapped_column(sa.ForeignKey("lims_user.id"), nullable=False)
    creator: Mapped["User"] = relationship("User", back_populates="preps", lazy="select")

    plates: Mapped[list["Plate"]] = relationship("Plate", back_populates="lab_prep", cascade="save-update, merge, delete, delete-orphan", lazy="select", order_by="Plate.id")

    prep_file: Mapped[Optional["MediaFile"]] = relationship(
        "MediaFile", lazy="select", viewonly=True,
        primaryjoin=f"and_(LabPrep.id == MediaFile.lab_prep_id, MediaFile.type == {MediaFileType.LIBRARY_PREP_FILE.id})",
    )

    libraries: Mapped[list["Library"]] = relationship("Library", back_populates="lab_prep", lazy="select", order_by="Library.id")
    pools: Mapped[list["Pool"]] = relationship("Pool", back_populates="lab_prep", lazy="select")
    media_files: Mapped[list["MediaFile"]] = relationship("MediaFile", lazy="select", cascade="all, delete-orphan")
    comments: Mapped[list["Comment"]] = relationship("Comment", lazy="select", cascade="all, delete-orphan", order_by="Comment.timestamp_utc.desc()")

    CHECKLIST_SKIPPED_LIBRARY_STATUSES = (LibraryStatus.FAILED, LibraryStatus.REJECTED, LibraryStatus.ARCHIVED, LibraryStatus.REMOVED)
    # Libraries already sequenced or only going through QC need no pool
    CHECKLIST_NO_POOL_LIBRARY_STATUSES = (LibraryStatus.SEQUENCED, LibraryStatus.SHARED, LibraryStatus.QC_PENDING, LibraryStatus.QC_COMPLETED)

    @property
    def is_qc(self) -> bool:
        """A QC prep: libraries are only quality-controlled, never pooled for sequencing."""
        return self.service_type == ServiceType.QC

    @property
    def prefix(self) -> str:
        """Name prefix: "QC" for QC preps, else the checklist's letter."""
        return LabPrep.prefix_for(self.checklist_type, self.service_type)

    @staticmethod
    def prefix_for(checklist_type: LabChecklistType, service_type: ServiceType) -> str:
        return "QC" if service_type == ServiceType.QC else checklist_type.identifier

    def get_checklist(self) -> dict:
        if orm.object_session(self) is None:
            raise orm.exc.DetachedInstanceError("Session must be open for checklist")
        
        libraries_added = len(self.libraries) > 0

        if self.is_qc:
            # QC: add libraries -> submit prep table -> complete
            prep_table_submitted = True if self.prep_file is not None else (False if libraries_added else None)
            return {
                "libraries_added": libraries_added,
                "prep_table_submitted": prep_table_submitted,
                "lab_prep_completed": self.status >= PrepStatus.COMPLETED if (libraries_added and prep_table_submitted) else None,
            }

        # Failed/rejected/archived/removed libraries need no further work and never block a step
        active_libraries = [library for library in self.libraries if library.status not in LabPrep.CHECKLIST_SKIPPED_LIBRARY_STATUSES]

        oligo_mux_required = any(library.mux_type in [MUXType.TENX_OLIGO, MUXType.TENX_ABC_HASH]  for library in active_libraries)
        flex_mux_required = any(library.mux_type == MUXType.TENX_FLEX_PROBE for library in active_libraries)
        on_chip_mux_required = any(library.mux_type == MUXType.TENX_ON_CHIP for library in active_libraries)

        oligo_mux_annotated = True
        flex_mux_annotated = True
        on_chip_mux_annotated = True

        oligo_mux_libraries_annotations_missing = set()
        flex_mux_libraries_annotations_missing = set()
        on_chip_mux_libraries_annotations_missing = set()

        for library in active_libraries:
            if library.mux_type is None:
                continue

            match library.mux_type:
                case MUXType.TENX_OLIGO | MUXType.TENX_ABC_HASH:
                    for link in library.sample_links:
                        if link.sample.status == SampleStatus.REJECTED:
                            continue
                        _oligo_mux_annotated = all(link.mux.get(key) for key in library.mux_type.mux_columns) if link.mux else False
                        if not _oligo_mux_annotated:
                            oligo_mux_libraries_annotations_missing.add(library.name)
                            oligo_mux_annotated = False
                case MUXType.TENX_FLEX_PROBE:
                    for link in library.sample_links:
                        if link.sample.status == SampleStatus.REJECTED:
                            continue
                        _flex_mux_annotated = all(link.mux.get(key) for key in library.mux_type.mux_columns) if link.mux else False
                        if not _flex_mux_annotated:
                            flex_mux_libraries_annotations_missing.add(library.name)
                            flex_mux_annotated = False
                case MUXType.TENX_ON_CHIP:
                    for link in library.sample_links:
                        if link.sample.status == SampleStatus.REJECTED:
                            continue
                        _on_chip_mux_annotated = all(link.mux.get(key) for key in library.mux_type.mux_columns) if link.mux else False
                        if not _on_chip_mux_annotated:
                            on_chip_mux_libraries_annotations_missing.add(library.name)
                            on_chip_mux_annotated = False
                case _:
                    continue        

        samples_pooled = (oligo_mux_required or flex_mux_required or on_chip_mux_required) if libraries_added else None
        mux_required = oligo_mux_required or flex_mux_required or on_chip_mux_required
        samples_muxed = (oligo_mux_annotated or not oligo_mux_required) and (flex_mux_annotated or not flex_mux_required) and (on_chip_mux_annotated or not on_chip_mux_required) if libraries_added else None

        if samples_pooled is False:
            for library in active_libraries:
                if library.mux_type is not None:
                    samples_pooled = True
                    break
                
        prep_table_submitted = True if self.prep_file is not None else (False if (libraries_added and samples_muxed) else None)

        protocols_selected = all(
            library.protocol_id is not None for library in active_libraries
        ) if (libraries_added and samples_muxed) else None

        libraries_read_structure_missing = [
            library.name for library in active_libraries if library.read_structure is None
        ]
        read_structures_set = not libraries_read_structure_missing if libraries_added else None

        library_fragment_sizes_measured = all(
            library.avg_fragment_size is not None for library in active_libraries
        ) if libraries_added else None

        libraries_indexed = all(
            library.is_indexed for library in active_libraries
        ) if libraries_added else None

        libraries_pooled = all(
            library.pool_id is not None or library.status in LabPrep.CHECKLIST_NO_POOL_LIBRARY_STATUSES
            for library in active_libraries
        ) if (libraries_added and libraries_indexed and samples_muxed) else None

        lab_prep_completed = self.status >= PrepStatus.COMPLETED if (libraries_added and libraries_pooled) else None

        return {
            "libraries_added": libraries_added,
            "samples_pooled": samples_pooled,
            "prep_table_submitted": prep_table_submitted,
            "oligo_mux_required": oligo_mux_required,
            "flex_mux_required": flex_mux_required,
            "on_chip_mux_required": on_chip_mux_required,
            "mux_required": mux_required,
            "library_fragment_sizes_measured": library_fragment_sizes_measured,
            "libraries_indexed": libraries_indexed,
            "libraries_pooled": libraries_pooled,
            "oligo_mux_annotated": oligo_mux_annotated,
            "flex_mux_annotated": flex_mux_annotated,
            "on_chip_mux_annotated": on_chip_mux_annotated,
            "oligo_mux_libraries_annotations_missing": oligo_mux_libraries_annotations_missing,
            "flex_mux_libraries_annotations_missing": flex_mux_libraries_annotations_missing,
            "on_chip_mux_libraries_annotations_missing": on_chip_mux_libraries_annotations_missing,
            "protocols_selected": protocols_selected,
            "read_structures_set": read_structures_set,
            "libraries_read_structure_missing": libraries_read_structure_missing,
            "lab_prep_completed": lab_prep_completed,
        }
    
    @property
    def mux_types(self) -> list[MUXType]:
        if "libraries" not in orm.attributes.instance_state(self).unloaded:
            return list[MUXType]({library.mux_type for library in self.libraries if library.mux_type is not None})
        
        from .Library import Library
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'num_libraries' attribute.")
        
        mux_types = session.query(Library.mux_type).where(
            (Library.lab_prep_id == self.id) &
            Library.mux_type.isnot(None)
        ).distinct().all()

        return [MUXType.get(mux_type) for (mux_type,) in mux_types]
    
    @hybrid_property
    def library_types(self) -> list[LibraryType]:  # type: ignore[override]
        if self._library_types is not None:
            return [LibraryType.get(type_id) for type_id in self._library_types]

        if "libraries" not in orm.attributes.instance_state(self).unloaded:
            types = set()
            for lib in self.libraries:
                types.add(lib.type)

            return sorted(types)
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'library_types' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_library_types was not populated via with_expression. "
                "Use orm.with_expression(LabPrep._library_types, LabPrep.library_types.expression) "
                "in your query options."
            )

        from .Library import Library
        library_types = session.query(Library.type).filter(Library.lab_prep_id == self.id).distinct().order_by(Library.type).all()
        return [LibraryType.get(library_type) for (library_type,) in library_types]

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
            *Q.library.where_clauses(lab_prep_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _library_types: Mapped[list[int] | None] = orm.query_expression()

    @hybrid_property
    def num_samples(self) -> int:  # type: ignore[override]
        if self._num_samples is not None:
            return self._num_samples

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'num_libraries' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_samples was not populated via with_expression. "
                "Use orm.with_expression(LabPrep._num_samples, LabPrep.num_samples.expression) "
                "in your query options."
            )
        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.sample.select(lab_prep_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_samples.expression
    def num_samples(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Sample import Sample

        return sa.select(
            sa.func.count(Sample.id)
        ).where(
            *Q.sample.where_clauses(lab_prep_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_samples: Mapped[int | None] = orm.query_expression()

    @hybrid_property
    def num_libraries(self) -> int:  # type: ignore[override]
        if self._num_libraries is not None:
            return self._num_libraries

        if "libraries" not in orm.attributes.instance_state(self).unloaded:
            return len(self.libraries)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'num_libraries' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_libraries was not populated via with_expression. "
                "Use orm.with_expression(LabPrep._num_libraries, LabPrep.num_libraries.expression) "
                "in your query options."
            )
        
        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.library.select(lab_prep_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_libraries.expression
    def num_libraries(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Library import Library
        return sa.select(
            sa.func.count(Library.id)
        ).where(
            *Q.library.where_clauses(lab_prep_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_libraries: Mapped[int | None] = orm.query_expression()
    
    @hybrid_property
    def num_pools(self) -> int:  # type: ignore[override]
        if self._num_pools is not None:
            return self._num_pools

        if "pools" not in orm.attributes.instance_state(self).unloaded:
            return len(self.pools)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'num_pools' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_pools was not populated via with_expression. "
                "Use orm.with_expression(LabPrep._num_pools, LabPrep.num_pools.expression) "
                "in your query options."
            )
        
        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.pool.select(lab_prep_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_pools.expression
    def num_pools(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Pool import Pool
        return sa.select(
            sa.func.count(Pool.id)
        ).where(
            *Q.pool.where_clauses(lab_prep_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_pools: Mapped[int | None] = orm.query_expression()
    
    @hybrid_property
    def num_files(self) -> int:  # type: ignore[override]
        if self._num_files is not None:
            return self._num_files

        if "files" not in orm.attributes.instance_state(self).unloaded:
            return len(self.media_files)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'num_files' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_files was not populated via with_expression. "
                "Use orm.with_expression(LabPrep._num_files, LabPrep.num_files.expression) "
                "in your query options."
            )
        
        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.media_file.select(lab_prep_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_files.expression
    def num_files(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .MediaFile import MediaFile
        return sa.select(
            sa.func.count(MediaFile.id)
        ).where(
            *Q.media_file.where_clauses(lab_prep_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_files: Mapped[int | None] = orm.query_expression()
    
    @hybrid_property
    def num_comments(self) -> int:  # type: ignore[override]
        if self._num_comments is not None:
            return self._num_comments

        if "comments" not in orm.attributes.instance_state(self).unloaded:
            return len(self.comments)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'num_comments' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_comments was not populated via with_expression. "
                "Use orm.with_expression(LabPrep._num_comments, LabPrep.num_comments.expression) "
                "in your query options."
            )
        
        from .. import queries as Q
        return session.scalar(sa.select(sa.func.count()).select_from(
            Q.comment.select(lab_prep_id=self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_comments.expression
    def num_comments(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Comment import Comment
        return sa.select(
            sa.func.count(Comment.id)
        ).where(
            *Q.comment.where_clauses(lab_prep_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_comments: Mapped[int | None] = orm.query_expression()
    
    @hybrid_property
    def num_plates(self) -> int:  # type: ignore[override]
        if self._num_plates is not None:
            return self._num_plates

        if "plates" not in orm.attributes.instance_state(self).unloaded:
            return len(self.plates)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'num_plates' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_plates was not populated via with_expression. "
                "Use orm.with_expression(LabPrep._num_plates, LabPrep.num_plates.expression) "
                "in your query options."
            )
        
        from .Plate import Plate
        return session.scalar(sa.select(sa.func.count()).select_from(
            sa.select(Plate).where(Plate.lab_prep_id == self.id).subquery()
        ))  # type: ignore[return-value]
    
    @num_plates.expression
    def num_plates(cls) -> sa.ScalarSelect[int]:
        from .Plate import Plate
        return sa.select(
            sa.func.count(Plate.id)
        ).where(
            Plate.lab_prep_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_plates: Mapped[int | None] = orm.query_expression()
    
    @property
    def identifier(self) -> str:
        return f"{self.prefix}{self.prep_number:04d}"
    
    @property
    def display_name(self) -> str:
        if self.name == self.identifier:
            return self.name
        
        return f"{self.name} [{self.identifier}]"
    
    def search_value(self) -> int:
        return self.id
    
    def search_name(self) -> str:
        return self.name
    
    def search_description(self) -> str:
        return self.identifier
    
    def __repr__(self) -> str:
        return f"LabPrep(id={self.id}, name='{self.name}')"
    
    def __str__(self) -> str:
        return self.__repr__()
    
    __table_args__ = (
        sa.Index(
            "trgm_lab_prep_name_idx",
            sa.text("lower(name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
        sa.Index(
            "trgm_lab_prep_name_compact_idx",
            sa.text("regexp_replace(lower(name), '[^a-z0-9]+', '', 'g') gin_trgm_ops"),
            postgresql_using="gin",
        ),
    )