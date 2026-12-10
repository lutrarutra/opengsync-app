from datetime import datetime, timezone
from typing import Optional, TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .. import localize
from ..categories import ExperimentStatus, FlowCellType, ExperimentWorkFlow, LibraryType, MediaFileType, SeqRequestStatus, BarcodeOrientation
from ..core.EnumColumn import EnumColumn
from ..core import read_structures
from .Base import Base
from . import links

if TYPE_CHECKING:
    from .Pool import Pool
    from .Sequencer import Sequencer
    from .User import User
    from .MediaFile import MediaFile
    from .Comment import Comment
    from .ChecklistLog import ChecklistLog
    from .SeqQuality import SeqQuality
    from .SeqRun import SeqRun
    from .Lane import Lane
    from .Library import Library
    from .DataPath import DataPath


class Experiment(Base):
    __tablename__ = "experiment"
    id: Mapped[int] = mapped_column(sa.Integer, default=None, primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(64), nullable=False, unique=True, index=True)
    
    timestamp_created_utc: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    timestamp_finished_utc: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True, default=None)
    
    r1_cycles: Mapped[int | None] = mapped_column(nullable=True)
    r2_cycles: Mapped[int | None] = mapped_column(nullable=True)
    i1_cycles: Mapped[int | None] = mapped_column(nullable=True)
    i2_cycles: Mapped[int | None] = mapped_column(nullable=True)

    workflow: Mapped[ExperimentWorkFlow] = mapped_column(EnumColumn[ExperimentWorkFlow](ExperimentWorkFlow), name="workflow_id", key="workflow")
    status: Mapped[ExperimentStatus] = mapped_column(EnumColumn[ExperimentStatus](ExperimentStatus), nullable=False, default=0, name="status_id", key="status", active_history=True)

    operator_id: Mapped[int] = mapped_column(sa.ForeignKey("lims_user.id"), nullable=False)
    operator: Mapped["User"] = relationship("User", lazy="select")

    sequencer_id: Mapped[int] = mapped_column(sa.ForeignKey("sequencer.id"), nullable=False)
    sequencer: Mapped["Sequencer"] = relationship("Sequencer", lazy="select")

    seq_run: Mapped[Optional["SeqRun"]] = relationship("SeqRun", lazy="joined", primaryjoin="Experiment.name == SeqRun.experiment_name", foreign_keys=name, post_update=True)
    lane_pooling_tables: Mapped[list["MediaFile"]] = relationship(
        "MediaFile", lazy="select", viewonly=True, uselist=True,
        primaryjoin=f"and_(Experiment.id == MediaFile.experiment_id, MediaFile.type == {MediaFileType.LANE_POOLING_TABLE.id})",
        order_by="desc(MediaFile.id)",
    )
    sequencer_loading_checklists: Mapped[list["MediaFile"]] = relationship(
        "MediaFile", lazy="select", viewonly=True, uselist=True,
        primaryjoin=f"and_(Experiment.id == MediaFile.experiment_id, MediaFile.type == {MediaFileType.SEQUENCER_LOADING_CHECKLIST.id})",
        order_by="desc(MediaFile.id)",
    )

    pools: Mapped[list["Pool"]] = relationship("Pool", lazy="select", back_populates="experiment")
    libraries: Mapped[list["Library"]] = relationship("Library", lazy="select", back_populates="experiment")
    lanes: Mapped[list["Lane"]] = relationship("Lane", lazy="select", order_by="Lane.number", cascade="all, delete, delete-orphan")
    media_files: Mapped[list["MediaFile"]] = relationship("MediaFile", lazy="select", cascade="all, delete-orphan", order_by="MediaFile.id.desc()")
    comments: Mapped[list["Comment"]] = relationship("Comment", lazy="select", cascade="all, delete-orphan", order_by="Comment.timestamp_utc.desc()")
    checklist_logs: Mapped[list["ChecklistLog"]] = relationship("ChecklistLog", lazy="select", cascade="all, delete-orphan", passive_deletes=True, order_by="ChecklistLog.timestamp_utc.desc()")
    read_qualities: Mapped[list["SeqQuality"]] = relationship("SeqQuality", back_populates="experiment", lazy="select", cascade="delete")
    laned_pool_links: Mapped[list[links.LanePoolLink]] = relationship("LanePoolLink", lazy="select", cascade="merge, save-update, delete, delete-orphan")
    data_paths: Mapped[list["DataPath"]] = relationship("DataPath", back_populates="experiment", lazy="select")

    manual_checklist: Mapped[dict[str, bool] | None] = mapped_column(MutableDict.as_mutable(JSONB), nullable=True, default=None)

    MANUAL_CHECKLIST_STEPS = ("check_barcode_clashes",)
    """Checklist steps checked by hand (stored in `manual_checklist`, logged in `checklist_logs`)."""

    def get_checklist(self) -> dict:
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session must be open for checklist")

        from .. import queries as Q
        from .SeqRequest import SeqRequest
        seq_requests = session.execute(
            Q.seq_request.select(experiment_id=self.id).options(
                orm.selectinload(SeqRequest.requestor),
                orm.selectinload(SeqRequest.group),
            ).order_by(SeqRequest.id)
        ).scalars().all()
        seq_requests_accepted = all(seq_request.status >= SeqRequestStatus.ACCEPTED for seq_request in seq_requests) if seq_requests else None

        pools_added = len(self.pools) > 0
        lanes_assigned = self.workflow.combined_lanes or all(len(pool.lane_links) > 0 for pool in self.pools) if pools_added else None

        from .Library import Library
        libraries = session.execute(
            Q.library.select(experiment_id=self.id).options(
                orm.selectinload(Library.indices), orm.selectinload(Library.protocol),
            ).order_by(Library.id)
        ).scalars().all()
        unindexed_libraries = [library for library in libraries if not library.indices]
        libraries_indexed = len(unindexed_libraries) == 0 if libraries else None
        indices_validated = all(
            index.orientation == BarcodeOrientation.FORWARD or index.is_kit_index()
            for library in libraries for index in library.indices
        ) if libraries else None

        # Every library needs a read structure (its own or its protocol's); reads longer than the run's cycles are flagged
        libraries_without_read_structure = [library for library in libraries if library.read_structure is None]
        read_structures_set = len(libraries_without_read_structure) == 0 if libraries else None
        read_structure_cycles: dict[int, dict[str, int] | None] = {}
        read_structure_warnings: dict[int, list[str]] = {}
        for library in libraries:
            if library.read_structure is None:
                continue
            cycles = read_structures.cycles_per_read(library.read_structure)
            read_structure_cycles[library.id] = cycles
            if cycles is None:
                read_structure_warnings[library.id] = ["Read structure cannot be mapped to R1, I1, I2 and R2."]
                continue
            for read in read_structures.SEQUENCING_READS:
                run_cycles = getattr(self, f"{read}_cycles")
                if run_cycles is not None and cycles.get(read, 0) > run_cycles:
                    read_structure_warnings.setdefault(library.id, []).append(
                        f"{read.upper()}: {cycles[read]} cycles, run has {run_cycles}."
                    )

        reads_assigned = True if pools_added else None
        missing_pool_reads = set()

        for lane in self.lanes:
            if len(lane.pool_links) == 1:
                continue
            
            for pool_link in lane.pool_links:
                if pool_link.num_m_reads is None:
                    reads_assigned = False if pools_added else None
                    missing_pool_reads.add(pool_link.pool.name)

        barcode_clashes_checked = bool((self.manual_checklist or {}).get("check_barcode_clashes")) if pools_added else None

        pool_qubits_measured = all(pool.qubit_concentration is not None for pool in self.pools) if pools_added else None
        pool_fragment_sizes_measured = all(pool.avg_fragment_size is not None for pool in self.pools) if pools_added else None
        # a lane without pools needs no pooling, measuring or loading (e.g. one pool on a 2-lane flow cell)
        laning_completed = all(len(lane.pool_links) <= 1 for lane in self.lanes) if pools_added else None

        if not laning_completed:
            if len(self.lane_pooling_tables) > 0:
                laning_completed = True if pools_added else None
                
        for pool in self.pools:
            if len(pool.lane_links) < 1:
                laning_completed = False if pools_added else None
                break
                
        # lanes without pools need no measuring or loading, but at least one lane must hold a pool
        laned_lanes = [lane for lane in self.lanes if lane.pool_links]
        lane_qubit_measured = len(laned_lanes) > 0
        lane_fragment_size_measured = len(laned_lanes) > 0
        missing_lane_qubits = set()
        missing_lane_fragment_sizes = set()

        for lane in laned_lanes:
            _lane_qubit_measured = lane.original_qubit_concentration is not None
            _lane_fragment_size_measured = lane.avg_fragment_size is not None

            lane_qubit_measured = lane_qubit_measured and _lane_qubit_measured
            lane_fragment_size_measured = lane_fragment_size_measured and _lane_fragment_size_measured
            if not _lane_qubit_measured:
                missing_lane_qubits.add(f"Lane {lane.number}")
            if not _lane_fragment_size_measured:
                missing_lane_fragment_sizes.add(f"Lane {lane.number}")

        # if the lane fragment sizes are not measured, check that we have the prerequisites
        if not lane_fragment_size_measured:
            if not laning_completed:
                lane_fragment_size_measured = None

        if not lane_qubit_measured:
            if not laning_completed:
                lane_qubit_measured = None

        flowcell_loaded = len(laned_lanes) > 0 and all(lane.is_loaded() for lane in laned_lanes)
        # if not all lanes are loaded, check that we have the prerequisites
        if not flowcell_loaded:
            if not lane_qubit_measured or not lane_fragment_size_measured:
                flowcell_loaded = None

        num_cycles_set = (
            self.r1_cycles is not None and
            self.r2_cycles is not None and
            self.i1_cycles is not None and
            self.i2_cycles is not None
        )

        loading_checklist_generated = len(self.sequencer_loading_checklists) > 0 if num_cycles_set else None

        return {
            "pools_added": pools_added,
            "lanes_assigned": lanes_assigned,
            "libraries": libraries,
            "libraries_indexed": libraries_indexed,
            "unindexed_libraries": unindexed_libraries,
            "indices_validated": indices_validated,
            "read_structures_set": read_structures_set,
            "libraries_without_read_structure": libraries_without_read_structure,
            "read_structure_cycles": read_structure_cycles,
            "read_structure_warnings": read_structure_warnings,
            "reads_assigned": reads_assigned,
            "barcode_clashes_checked": barcode_clashes_checked,
            "missing_pool_reads": missing_pool_reads,
            "pool_qubits_measured": pool_qubits_measured,
            "pool_fragment_sizes_measured": pool_fragment_sizes_measured,
            "seq_requests": seq_requests,
            "seq_requests_accepted": seq_requests_accepted,
            "lane_qubit_measured": lane_qubit_measured,
            "missing_lane_qubits": missing_lane_qubits,
            "lane_fragment_size_measured": lane_fragment_size_measured,
            "missing_lane_fragment_sizes": missing_lane_fragment_sizes,
            "laning_completed": laning_completed,
            "flowcell_loaded": flowcell_loaded,
            "num_cycles_set": num_cycles_set,
            "loading_checklist_generated": loading_checklist_generated,
        }
    
    def get_loaded_reads(self) -> float:
        if orm.object_session(self) is None:
            raise orm.exc.DetachedInstanceError("Session must be open")
        reads = 0.0
        for lane in self.lanes:
            for link in lane.pool_links:
                if link.num_m_reads is not None:
                    reads += link.num_m_reads
        return reads
    
    def get_demultiplexed_reads(self, include_undetermined: bool = True) -> int:
        if orm.object_session(self) is None:
            raise orm.exc.DetachedInstanceError("Session must be open")
        reads = 0
        for lane in self.read_qualities:
            if not include_undetermined and lane.library_id is None:
                continue
            reads += lane.num_reads
        return reads
    
    @property
    def lanes_map(self) -> dict[int, list[int]]:
        if (_ := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session detached, cannot access 'num_libraries' attribute.")
        
        lanes: dict[int, list[int]] = {}

        for lane in self.lanes:
            lanes[lane.number] = []
            
            for link in lane.pool_links:
                lanes[link.lane_num].append(link.pool_id)

        return lanes

    @hybrid_property
    def library_types(self) -> list[LibraryType]:  # type: ignore[override]
        if self._library_types is not None:
            return [LibraryType.get(type_id) for type_id in self._library_types]

        if "libraries" not in orm.attributes.instance_state(self).unloaded:
            types = {library.type for library in self.libraries}
            return sorted(types)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'library_types' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_library_types was not populated via with_expression. "
                "Use orm.with_expression(Experiment._library_types, Experiment.library_types.expression) "
                "in your query options."
            )

        from .Library import Library
        library_types = session.query(Library.type).filter(Library.experiment_id == self.id).distinct().order_by(Library.type).all()
        return [LibraryType.get(library_type) for (library_type,) in library_types]

    @library_types.expression
    def library_types(cls):
        from .Library import Library
        return sa.select(
            sa.func.coalesce(
                sa.func.array_agg(sa.distinct(Library.type)),
                sa.cast(sa.text("'{}'"), sa.ARRAY(sa.Integer))
            )
        ).where(
            Library.experiment_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _library_types: Mapped[list[int] | None] = orm.query_expression()

    @hybrid_property
    def num_pools(self) -> int:  # type: ignore[override]
        if self._num_pools is not None:
            return self._num_pools

        if "pools" not in orm.attributes.instance_state(self).unloaded:
            return len(self.pools)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_pools' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_pools was not populated via with_expression. "
                "Use orm.with_expression(Experiment._num_pools, Experiment.num_pools.expression) "
                "in your query options."
            )

        from .Pool import Pool
        return session.query(sa.func.count(Pool.id)).filter(Pool.experiment_id == self.id).scalar()  # type: ignore[arg-type]
    
    @num_pools.expression
    def num_pools(cls) -> sa.ScalarSelect[int]:
        from .Pool import Pool
        return sa.select(
            sa.func.count(Pool.id)
        ).where(
            Pool.experiment_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_pools: Mapped[int | None] = orm.query_expression()
    
    @hybrid_property
    def num_libraries(self) -> int:  # type: ignore[override]
        if self._num_libraries is not None:
            return self._num_libraries

        if "libraries" not in orm.attributes.instance_state(self).unloaded:
            return len(self.libraries)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_libraries' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_libraries was not populated via with_expression. "
                "Use orm.with_expression(Experiment._num_libraries, Experiment.num_libraries.expression) "
                "in your query options."
            )

        from .Library import Library
        return session.query(sa.func.count(Library.id)).filter(Library.experiment_id == self.id).scalar()
    
    @num_libraries.expression
    def num_libraries(cls) -> sa.ScalarSelect[int]:
        from .Library import Library
        return sa.select(
            sa.func.count(Library.id)
        ).where(
            Library.experiment_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_libraries: Mapped[int | None] = orm.query_expression()

    @hybrid_property
    def num_seq_requests(self) -> int:  # type: ignore[override]
        if self._num_seq_requests is not None:
            return self._num_seq_requests

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_seq_requests' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_seq_requests was not populated via with_expression. "
                "Use orm.with_expression(Experiment._num_seq_requests, Experiment.num_seq_requests.expression) "
                "in your query options."
            )

        return session.execute(sa.select(type(self).num_seq_requests).where(type(self).id == self.id)).scalar_one()

    @num_seq_requests.expression
    def num_seq_requests(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .SeqRequest import SeqRequest
        return sa.select(
            sa.func.count(SeqRequest.id)
        ).where(
            *Q.seq_request.where_clauses(experiment_id=cls.id)  # type: ignore[arg-type]
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_seq_requests: Mapped[int | None] = orm.query_expression()
    
    @hybrid_property
    def num_files(self) -> int:  # type: ignore[override]
        if self._num_files is not None:
            return self._num_files

        if "media_files" not in orm.attributes.instance_state(self).unloaded:
            return len(self.media_files)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_files' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_files was not populated via with_expression. "
                "Use orm.with_expression(Experiment._num_files, Experiment.num_files.expression) "
                "in your query options."
            )

        from .MediaFile import MediaFile
        return session.query(sa.func.count(MediaFile.id)).filter(MediaFile.experiment_id == self.id).scalar()
    
    @num_files.expression
    def num_files(cls) -> sa.ScalarSelect[int]:
        from .MediaFile import MediaFile
        return sa.select(
            sa.func.count(sa.distinct(MediaFile.id))
        ).where(
            MediaFile.experiment_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_files: Mapped[int | None] = orm.query_expression()
    
    @hybrid_property
    def num_comments(self) -> int:  # type: ignore[override]
        if self._num_comments is not None:
            return self._num_comments

        if "comments" not in orm.attributes.instance_state(self).unloaded:
            return len(self.comments)
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_comments' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_comments was not populated via with_expression. "
                "Use orm.with_expression(Experiment._num_comments, Experiment.num_comments.expression) "
                "in your query options."
            )

        from .Comment import Comment
        return session.query(sa.func.count(Comment.id)).filter(Comment.experiment_id == self.id).scalar()
    
    @num_comments.expression
    def num_comments(cls) -> sa.ScalarSelect[int]:
        from .Comment import Comment
        return sa.select(
            sa.func.count(Comment.id)
        ).where(
            Comment.experiment_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_comments: Mapped[int | None] = orm.query_expression()
    
    @property
    def num_dilutions(self) -> int:
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_dilutions' attribute.")
        
        from .. import queries as Q
        from .PoolDilution import PoolDilution
        return session.query(sa.func.count(PoolDilution.id)).where(
            sa.select(1).where(
                *Q.pool.where_clauses(experiment_id=self.id),
                PoolDilution.pool_id == Q.pool.Pool.id
            ).correlate_except(Q.pool.Pool).exists()
        ).scalar()
    
    @hybrid_property
    def num_projects(self) -> int:  # type: ignore[override]
        if self._num_projects is not None:
            return self._num_projects

        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'num_projects' attribute.")

        if self._is_async_context():
            raise RuntimeError(
                "_num_projects was not populated via with_expression. "
                "Use orm.with_expression(Experiment._num_projects, Experiment.num_projects.expression) "
                "in your query options."
            )
        
        from .. import queries as Q
        from .Project import Project

        return session.query(sa.func.count(Project.id)).where(
            *Q.project.where_clauses(experiment_id=self.id)
        ).scalar()
    
    @num_projects.expression
    def num_projects(cls) -> sa.ScalarSelect[int]:
        from .. import queries as Q
        from .Project import Project

        return sa.select(
            sa.func.count(Project.id)
        ).where(
            *Q.project.where_clauses(experiment_id=cls.id)
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_projects: Mapped[int | None] = orm.query_expression()
    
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
                "Use orm.with_expression(Experiment._num_data_paths, Experiment.num_data_paths.expression) "
                "in your query options."
            )

        from .DataPath import DataPath
        return session.query(sa.func.count(DataPath.id)).filter(DataPath.experiment_id == self.id).scalar()
    
    @num_data_paths.expression
    def num_data_paths(cls) -> sa.ScalarSelect[int]:
        from .DataPath import DataPath
        return sa.select(
            sa.func.count(DataPath.id)
        ).where(
            DataPath.experiment_id == cls.id
        ).correlate(cls).scalar_subquery()  # type: ignore[arg-type]

    _num_data_paths: Mapped[int | None] = orm.query_expression()

    @property
    def lane_pooling_table(self) -> "MediaFile | None":
        if "lane_pooling_tables" not in orm.attributes.instance_state(self).unloaded:
            return self.lane_pooling_tables[0] if len(self.lane_pooling_tables) > 0 else None
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'lane_pooling_table' attribute.")
        from .MediaFile import MediaFile
        return session.query(MediaFile).filter(
            MediaFile.experiment_id == self.id,
            MediaFile.type == MediaFileType.LANE_POOLING_TABLE
        ).order_by(MediaFile.id.desc()).first()
    
    @property
    def sequencer_loading_checklist(self) -> "MediaFile | None":
        if "sequencer_loading_checklist" not in orm.attributes.instance_state(self).unloaded:
            return self.sequencer_loading_checklists[0] if len(self.sequencer_loading_checklists) > 0 else None
        
        if (session := orm.object_session(self)) is None:
            raise orm.exc.DetachedInstanceError("Session is detached, cannot access 'sequencer_loading_checklist' attribute.")
        from .MediaFile import MediaFile
        return session.query(MediaFile).filter(
            MediaFile.experiment_id == self.id,
            MediaFile.type == MediaFileType.SEQUENCER_LOADING_CHECKLIST
        ).order_by(MediaFile.id.desc()).first()

    @property
    def flowcell_type(self) -> FlowCellType:
        return self.workflow.flow_cell_type
    
    @property
    def timestamp_created(self) -> datetime:
        return localize(self.timestamp_created_utc)
    
    @property
    def timestamp_finished(self) -> datetime | None:
        if self.timestamp_finished_utc is None:
            return None
        return localize(self.timestamp_finished_utc)
    
    @property
    def read_config(self) -> str:
        return f"{self.r1_cycles if self.r1_cycles is not None else 'X'}-{self.i1_cycles if self.i1_cycles is not None else 'X'}-{self.i2_cycles if self.i2_cycles is not None else 'X'}-{self.r2_cycles if self.r2_cycles is not None else 'X'}"
    
    def is_deleteable(self) -> bool:
        return self.status == ExperimentStatus.DRAFT
    
    def is_editable(self) -> bool:
        return self.status == ExperimentStatus.DRAFT
    
    def is_submittable(self) -> bool:
        return self.status == ExperimentStatus.DRAFT
    
    def timestamp_created_str(self, fmt: str = "%Y-%m-%d %H:%M") -> str:
        return self.timestamp_created.strftime(fmt)
    
    def timestamp_finished_str(self, fmt: str = "%Y-%m-%d %H:%M") -> str:
        if (ts := self.timestamp_finished) is None:
            return ""
        return ts.strftime(fmt)
    
    @property
    def num_lanes(self) -> int:
        return self.flowcell_type.num_lanes
    
    def __str__(self) -> str:
        return f"Experiment(id={self.id}, name={self.name}, flowcell={self.flowcell_type.name}, workflow={self.workflow.name}, status={self.status.name})"
    
    def __repr__(self) -> str:
        return str(self)
    
    def search_name(self) -> str:
        return self.name
    
    def search_value(self) -> int:
        return self.id
    
    def m_reads_planned(self) -> float:
        reads = 0.0
        for lane in self.lanes:
            reads += lane.m_reads_planned()
        return reads
    
    def match_seq_run_config(self) -> bool | None:
        if self.seq_run is None:
            return None
        r1_ok = (self.r1_cycles == self.seq_run.r1_cycles) or (self.seq_run.r1_cycles is None and not self.r1_cycles)
        r2_ok = (self.r2_cycles == self.seq_run.r2_cycles) or (self.seq_run.r2_cycles is None and not self.r2_cycles)
        i1_ok = (self.i1_cycles == self.seq_run.i1_cycles) or (self.seq_run.i1_cycles is None and not self.i1_cycles)
        i2_ok = (self.i2_cycles == self.seq_run.i2_cycles) or (self.seq_run.i2_cycles is None and not self.r2_cycles)
        return r1_ok and r2_ok and i1_ok and i2_ok
    
    __table_args__ = (
        sa.Index(
            "trgm_experiment_name_idx",
            sa.text("lower(name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
        sa.Index(
            "trgm_experiment_name_compact_idx",
            sa.text("regexp_replace(lower(name), '[^a-z0-9]+', '', 'g') gin_trgm_ops"),
            postgresql_using="gin",
        ),
    )