import uuid
from typing import Optional

import sqlalchemy as sa

from opengsync_db import SyncSession, models, actions, queries as Q

from opengsync_db.categories import (
    LibraryType, DataDeliveryMode, UserRole, FeatureType, ExperimentWorkFlow, SequencerModel,
    ReadType, ExperimentStatus, PoolType, SubmissionType, MediaFileType, ServiceType,
    GroupType, LibraryStatus, KitType, IndexType, RunStatus, TaskStatus, FlowCellType,
    LabChecklistType,
)


def create_user(session: SyncSession) -> models.User:
    _uuid = str(uuid.uuid1())
    return session.save(Q.user.create(
        email=f"{_uuid}@email.com",
        first_name=_uuid,
        last_name=_uuid,
        role=UserRole.CLIENT,
        hashed_password=_uuid,
    ), flush=True)
    

def create_project(session: SyncSession, user: models.User) -> models.Project:
    _uuid = str(uuid.uuid1())
    return session.save(Q.project.create(
        title=_uuid,
        description=_uuid,
        owner_id=user.id,
    ), flush=True)


def create_contact(session: SyncSession) -> models.Contact:
    _uuid = str(uuid.uuid1())
    return session.save(Q.contact.create(
        name=_uuid,
    ), flush=True)


def create_seq_request(
    session: SyncSession,
    user: models.User,
    submission_type: SubmissionType = SubmissionType.POOLED_LIBRARIES,
) -> models.SeqRequest:
    _uuid = str(uuid.uuid1())
    contact = create_contact(session)
    organization = create_contact(session)
    return session.save(Q.seq_request.create(
        name=_uuid,
        data_delivery_mode=DataDeliveryMode.ALIGNMENT,
        description=_uuid,
        requestor=user,
        read_type=ReadType.PAIRED_END,
        organization_contact=organization,
        contact_person=contact,
        billing_contact=contact,
        group=None,
        submission_type=submission_type,
    ), flush=True)


def organism(session: SyncSession, name: str = "Human") -> models.Organism:
    """A seeded organism (tests/conftest.py SEED_ORGANISMS), or a new verified one with that name."""
    if (found := session.first(Q.organism.select(name=name))) is not None:
        return found
    return session.save(Q.organism.create(name=name, verified=True), flush=True)


def create_sample(
    session: SyncSession, user: models.User, project: models.Project, organism_name: str = "Human",
) -> models.Sample:
    _uuid = str(uuid.uuid1())
    return session.save(Q.sample.create(
        name=_uuid,
        owner_id=user.id,
        project_id=project.id,
        status=None,
        organism_id=organism(session, organism_name).id,
    ), flush=True)


def create_library(session: SyncSession, user: models.User, seq_request: models.SeqRequest) -> models.Library:
    _uuid = str(uuid.uuid1())
    return session.save(Q.library.create(
        name=_uuid,
        sample_name=_uuid,
        owner_id=user.id,
        seq_request_id=seq_request.id,
        library_type=LibraryType.BULK_RNA_SEQ,
        service_type=ServiceType.CUSTOM,
        clone_number=0,
        status=LibraryStatus.DRAFT
    ), flush=True)


def create_pool(session: SyncSession, user: models.User, seq_request: models.SeqRequest) -> models.Pool:
    _uuid = str(uuid.uuid1())
    return session.save(Q.pool.create(
        name=_uuid,
        owner_id=user.id,
        contact_name=_uuid,
        contact_email=_uuid,
        seq_request_id=seq_request.id,
        pool_type=PoolType.EXTERNAL,
        clone_number=0,
    ), flush=True)


def put_library_in_experiment(session: SyncSession, library: models.Library, experiment: models.Experiment) -> models.Pool:
    """A library is in an experiment only through its pool (fk_library_pool_experiment), so this
    pools it into a pool of the experiment (one per experiment and request, created without lanes)."""
    pool = session.scalars(sa.select(models.Pool).where(
        models.Pool.experiment_id == experiment.id, models.Pool.seq_request_id == library.seq_request_id,
    )).first()
    if pool is None:
        pool = create_pool(session, library.owner, session.get_one(Q.seq_request.select(id=library.seq_request_id)))
        pool.experiment_id = experiment.id
        session.flush()
    actions.set_library_pool(session, library, pool)
    session.flush()
    return pool


def create_feature(session: SyncSession, kit: models.FeatureKit | None = None) -> models.Feature:
    _uuid = str(uuid.uuid1())[:10]
    return session.save(Q.feature.create(
        identifier=None,
        name=_uuid,
        sequence=_uuid,
        pattern="pattern",
        read="R2",
        type=FeatureType.ANTIBODY,
        feature_kit_id=kit.id if kit else None,
    ), flush=True)


def create_feature_kit(
    session: SyncSession,
) -> models.FeatureKit:
    _uuid = str(uuid.uuid1())
    return session.save(Q.feature_kit.create(
        name=_uuid,
        identifier=_uuid[:10],
        type=FeatureType.ANTIBODY
    ), flush=True)


def create_sequencer(session: SyncSession) -> models.Sequencer:
    return session.save(Q.sequencer.create(
        name=uuid.uuid1().hex,
        model=SequencerModel.NOVA_SEQ_6000,
    ), flush=True)


def create_experiment(session: SyncSession, user: models.User, workflow: ExperimentWorkFlow) -> models.Experiment:
    _uuid = str(uuid.uuid1())
    return session.save(Q.experiment.create(
        name=_uuid[:5],
        workflow=workflow,
        status=ExperimentStatus.DRAFT,
        sequencer_id=create_sequencer(session).id,
        r1_cycles=1,
        i1_cycles=1,
        operator_id=user.id,
        r2_cycles=1,
        i2_cycles=1,
    ), flush=True)


def create_file(
    session: SyncSession, seq_request: Optional[models.SeqRequest] = None,
    experiment: Optional[models.Experiment] = None, lab_prep: Optional[models.LabPrep] = None,
    uploader: Optional[models.User] = None,
) -> models.MediaFile:
    _uuid = str(uuid.uuid1())

    return session.save(Q.media_file.create(
        name=_uuid,
        type=MediaFileType.CUSTOM,
        extension=".txt",
        uploader_id=(uploader or create_user(session)).id,
        size_bytes=1,
        uuid=_uuid,
        seq_request_id=seq_request.id if seq_request else None,
        experiment_id=experiment.id if experiment else None,
        lab_prep_id=lab_prep.id if lab_prep else None,
    ), flush=True)


def create_group(
    session: SyncSession,
) -> models.Group:
    _uuid = str(uuid.uuid1())
    return session.save(Q.group.create(
        name=_uuid,
        type=GroupType.COLLABORATION
    ), flush=True)


def create_kit(session: SyncSession) -> models.Kit:
    _uuid = str(uuid.uuid1())
    return session.save(Q.kit.create(
        name=_uuid,
        identifier=_uuid[:12],
        kit_type=KitType.LIBRARY_KIT,
    ), flush=True)


def create_index_kit(session: SyncSession) -> models.IndexKit:
    _uuid = str(uuid.uuid1())
    return session.save(Q.index_kit.create(
        name=_uuid,
        identifier=_uuid[:12],
        type=IndexType.DUAL_INDEX,
        supported_protocol_ids=[],
    ), flush=True)


def create_protocol(session: SyncSession) -> models.Protocol:
    _uuid = str(uuid.uuid1())
    return session.save(Q.protocol.create(
        name=_uuid,
        service_type=ServiceType.CUSTOM,
    ), flush=True)


def create_seq_run(session: SyncSession) -> models.SeqRun:
    _uuid = str(uuid.uuid1())
    return session.save(Q.seq_run.create(
        experiment_name=_uuid[:20],
        status=RunStatus.RUNNING,
        instrument_name=_uuid[:20],
        run_folder=_uuid,
        flowcell_id=_uuid[:20],
        read_type=ReadType.PAIRED_END,
        r1_cycles=1, i1_cycles=1, r2_cycles=1, i2_cycles=1,
    ), flush=True)


def create_pool_design(session: SyncSession) -> models.PoolDesign:
    _uuid = str(uuid.uuid1())
    return session.save(Q.pool_design.create(
        name=_uuid,
        num_m_requested_reads=1.0,
        cycles_r1=1,
        cycles_i1=1,
        cycles_i2=1,
        cycles_r2=1,
    ), flush=True)


def create_flow_cell_design(session: SyncSession) -> models.FlowCellDesign:
    _uuid = str(uuid.uuid1())
    return session.save(Q.flow_cell_design.create(
        name=_uuid,
    ), flush=True)


def create_todo_comment(
    session: SyncSession,
    user: models.User,
    pool_design_id: int | None = None,
    flow_cell_design_id: int | None = None,
) -> models.TODOComment:
    _uuid = str(uuid.uuid1())
    return session.save(Q.todo_comment.create(
        text=_uuid,
        author=user,
        status=TaskStatus.IN_PROGRESS,
        pool_design_id=pool_design_id,
        flow_cell_design_id=flow_cell_design_id,
    ), flush=True)


def create_plate(session: SyncSession, user: models.User) -> models.Plate:
    _uuid = str(uuid.uuid1())
    return session.save(Q.plate.create(
        name=_uuid,
        num_cols=12,
        num_rows=8,
        owner=user,
    ), flush=True)


def create_lab_prep(session: SyncSession, user: models.User) -> models.LabPrep:
    _uuid = uuid.uuid1()
    return session.save(Q.lab_prep.create(
        name=str(_uuid)[:12],
        creator=user,
        number=_uuid.int % 1_000_000,
        checklist_type=LabChecklistType.CUSTOM,
        service_type=ServiceType.CUSTOM,
    ), flush=True)
