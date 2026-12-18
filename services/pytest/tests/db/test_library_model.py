import uuid

import pytest

from opengsync_db import SyncSession, actions, categories as C, queries as Q

from .create_units import (
    create_user, create_project, create_seq_request, create_sample, create_library,
    create_feature, create_pool, create_experiment, create_protocol
)  # noqa


def test_library_qc_can_be_upserted_and_deleted(session: SyncSession):
    user = create_user(session)
    seq_request = create_seq_request(session, user)
    library = create_library(session, user, seq_request)

    library.set_qc({"yield": 10, "purity": 0.95})
    session.save(library)
    session.commit()

    library.set_qc({"yield": 12, "quality": "pass"})
    session.save(library)
    session.commit()
    session.refresh(library)

    assert library.qc == {"yield": 12, "purity": 0.95, "quality": "pass"}

    library.delete_qc(["purity", "quality"])
    session.save(library)
    session.commit()
    session.refresh(library)

    assert library.qc == {"yield": 12}

    library.delete_qc(["yield"])
    session.save(library)
    session.commit()
    session.refresh(library)

    assert library.qc is None

    with pytest.raises(KeyError):
        library.delete_qc(["yield"])


def test_library_links(session: SyncSession):
    user = create_user(session)
    project = create_project(session, user)
    seq_request = create_seq_request(session, user)
    sample = create_sample(session, user, project)
    
    NUM_LIBRARIES = 10

    libraries = []
    for _ in range(NUM_LIBRARIES):
        library = create_library(session, user, seq_request)
        actions.link_sample_library(
            session, sample.id, library.id,
            mux=dict(barcode="sequence", pattern="pattern", read="read"),
        )
        libraries.append(library)
    
    session.refresh(user)
    assert user is not None
    assert len(user.libraries) == NUM_LIBRARIES

    session.refresh(project)
    assert len(project.samples) == 1
    assert project.num_samples == 1
    assert len(project.libraries) == NUM_LIBRARIES

    session.refresh(seq_request)
    assert seq_request is not None
    assert len(seq_request.libraries) == NUM_LIBRARIES
    assert seq_request.num_libraries == NUM_LIBRARIES

    session.refresh(sample)
    assert sample is not None
    assert len(sample.library_links) == NUM_LIBRARIES
    assert sample.num_libraries == NUM_LIBRARIES

    session.delete(libraries[0], flush=True)

    session.refresh(user)
    assert user is not None
    assert len(user.libraries) == NUM_LIBRARIES - 1

    session.refresh(seq_request)
    assert seq_request is not None
    assert len(seq_request.libraries) == NUM_LIBRARIES - 1
    assert seq_request.num_libraries == NUM_LIBRARIES - 1

    session.refresh(sample)
    assert sample is not None
    assert len(sample.library_links) == NUM_LIBRARIES - 1
    assert sample.num_libraries == NUM_LIBRARIES - 1
    assert session.count(Q.sample.select()) == 1

    session.delete(seq_request, flush=True)
    assert session.first(Q.seq_request.select(id=seq_request.id)) is None
    assert session.count(Q.library.select()) == 0
    assert session.count(Q.sample.select()) == 0
    assert session.first(Q.sample.select(id=sample.id)) is None

    session.refresh(user)
    assert user is not None
    assert len(user.libraries) == 0
    assert len(user.requests) == 0

    session.refresh(project)
    assert project is not None
    assert len(project.samples) == 0
    assert project.num_samples == 0
    assert len(project.libraries) == 0


def test_library_feature_link(session: SyncSession):
    user = create_user(session)
    seq_request = create_seq_request(session, user)

    NUM_LIBRARIES = 10
    NUM_FEATURES = 10

    num_prev_features = len(session.get_all(Q.feature.select(), limit=None))
    num_prev_libraries = len(session.get_all(Q.library.select(), limit=None))

    features = []
    for _ in range(NUM_FEATURES):
        features.append(create_feature(session))

    libraries = []
    for _ in range(NUM_LIBRARIES):
        library = create_library(session, user, seq_request)
        libraries.append(library)

        for feature in features:
            actions.link_feature_library(session, feature.id, library.id)

    assert len(session.get_all(Q.feature.select(), limit=None)) == num_prev_features + NUM_FEATURES
    assert len(session.get_all(Q.library.select(), limit=None)) == num_prev_libraries + NUM_LIBRARIES
    assert len(session.get_all(Q.library.select(), limit=None)) == session.count(Q.library.select())

    session.delete(libraries[0], flush=True)

    assert session.count(Q.feature.select()) == num_prev_features + NUM_FEATURES
    assert session.count(Q.library.select()) == num_prev_libraries + NUM_LIBRARIES - 1

    session.refresh(seq_request)
    session.delete(seq_request)

    assert session.count(Q.feature.select()) == num_prev_features
    assert session.count(Q.library.select()) == num_prev_libraries


def test_experiment_link(session: SyncSession):
    user = create_user(session)
    seq_request = create_seq_request(session, user)

    library_1 = create_library(session, user, seq_request)
    library_2 = create_library(session, user, seq_request)

    pool_1 = create_pool(session, user, seq_request=seq_request)
    pool_2 = create_pool(session, user, seq_request=seq_request)

    experiment = create_experiment(session, user, C.ExperimentWorkFlow.MISEQ_v2)

    library_1.pool_id = pool_1.id
    library_2.pool_id = pool_2.id

    assert len(experiment.libraries) == 0
    assert len(experiment.pools) == 0

    session.refresh(library_1)
    session.refresh(library_2)
    session.refresh(pool_1)
    session.refresh(pool_2)

    assert len(pool_1.libraries) == 1
    assert len(pool_2.libraries) == 1

    actions.link_pool_experiment(session, pool=pool_1,experiment=experiment)

    actions.link_pool_experiment(session, pool=pool_2, experiment=experiment)

    session.refresh(experiment)

    assert len(experiment.pools) == 2
    assert len(experiment.libraries) == 2

    actions.unlink_pool_experiment(session, pool_id=pool_1.id, experiment_id=experiment.id)

    session.refresh(experiment)

    assert len(experiment.pools) == 1
    assert len(experiment.libraries) == 1

    actions.unlink_pool_experiment(session, pool_id=pool_2.id,experiment_id=experiment.id)

    session.refresh(experiment)
    assert len(experiment.pools) == 0
    assert len(experiment.libraries) == 0


def test_library_select_barcode_orientation_in(session: SyncSession):
    user = create_user(session)
    seq_request = create_seq_request(session, user)
    forward = create_library(session, user, seq_request)
    mixed = create_library(session, user, seq_request)
    unset = create_library(session, user, seq_request)
    unindexed = create_library(session, user, seq_request)

    for library, orientations in [
        (forward, [C.BarcodeOrientation.FORWARD]),
        (mixed, [C.BarcodeOrientation.FORWARD, C.BarcodeOrientation.FORWARD_NOT_VALIDATED]),
        (unset, [None]),
    ]:
        for orientation in orientations:
            session.save(Q.library_index.create(
                library_id=library.id, name_i7=None, name_i5=None, sequence_i7="ACGTACGT", sequence_i5=None,
                index_kit_i7_id=None, index_kit_i5_id=None, orientation=orientation,
            ))
    session.commit()

    def selected_ids(orientations: list[C.BarcodeOrientation | None]) -> set[int]:
        stmt = Q.library.select(seq_request_id=seq_request.id, barcode_orientation_in=orientations)
        return {library.id for library in session.execute(stmt).scalars().all()}

    assert selected_ids([C.BarcodeOrientation.FORWARD_NOT_VALIDATED]) == {mixed.id}
    assert selected_ids([C.BarcodeOrientation.FORWARD]) == {forward.id, mixed.id}
    assert selected_ids([None]) == {unset.id}
    assert selected_ids([None, C.BarcodeOrientation.FORWARD_NOT_VALIDATED]) == {unset.id, mixed.id}
    assert unindexed.id not in selected_ids([None, C.BarcodeOrientation.FORWARD, C.BarcodeOrientation.FORWARD_NOT_VALIDATED])


def _create_library(session: SyncSession, seq_request, user, **kwargs):
    return session.save(Q.library.create(
        sample_name="protocol_sample",
        owner_id=user.id,
        seq_request_id=seq_request.id,
        library_type=C.LibraryType.BULK_RNA_SEQ,
        service_type=C.ServiceType.CUSTOM,
        clone_number=0,
        status=C.LibraryStatus.DRAFT,
        **kwargs,
    ), flush=True)


def test_library_create_with_protocol(session: SyncSession):
    user = create_user(session)
    seq_request = create_seq_request(session, user)
    protocol = create_protocol(session)

    library = _create_library(session, seq_request, user, protocol_id=protocol.id)
    session.commit()
    session.expire_all()

    library = session.get_one(Q.library.select(id=library.id))
    assert library.protocol_id == protocol.id
    assert library.protocol is not None and library.protocol.name == protocol.name


def test_library_create_protocol_defaults_to_none(session: SyncSession):
    user = create_user(session)
    seq_request = create_seq_request(session, user)

    library = _create_library(session, seq_request, user)
    session.commit()
    session.expire_all()

    library = session.get_one(Q.library.select(id=library.id))
    assert library.protocol_id is None
    assert library.protocol is None


def test_library_protocol_set_null_on_protocol_delete(session: SyncSession):
    user = create_user(session)
    seq_request = create_seq_request(session, user)
    protocol = create_protocol(session)
    library = _create_library(session, seq_request, user, protocol_id=protocol.id)
    session.commit()

    session.delete(protocol)
    session.commit()
    session.expire_all()

    assert session.get_one(Q.library.select(id=library.id)).protocol_id is None


def test_library_name_is_derived_from_sample_name_and_type(session: SyncSession):
    user = create_user(session)
    seq_request = create_seq_request(session, user)

    library = _create_library(session, seq_request, user)
    assert library.name == f"protocol_sample_{C.LibraryType.BULK_RNA_SEQ.identifier}"

    library.sample_name = "Renamed"
    assert library.name == f"Renamed_{C.LibraryType.BULK_RNA_SEQ.identifier}"

    library.type = C.LibraryType.WGS
    assert library.name == f"Renamed_{C.LibraryType.WGS.identifier}"

    # Persisted, and still derived on an expired (reloaded) instance
    session.commit()
    session.expire_all()
    library = session.get_one(Q.library.select(id=library.id))
    assert library.name == f"Renamed_{C.LibraryType.WGS.identifier}"
    library.type = C.LibraryType.BULK_RNA_SEQ
    assert library.name == f"Renamed_{C.LibraryType.BULK_RNA_SEQ.identifier}"


def test_legacy_library_name_kept_until_sample_name_or_type_changes(session: SyncSession):
    """Re-assigning unchanged values (e.g. a form that saves every field) does not rename a library
    whose stored name predates the convention."""
    user = create_user(session)
    seq_request = create_seq_request(session, user)
    library = _create_library(session, seq_request, user)
    library.name = "S020_RRNADEPL"  # legacy, e.g. sample name 'protocol_sample'
    session.commit()

    library.sample_name = library.sample_name
    library.type = library.type
    assert library.name == "S020_RRNADEPL"

    library.sample_name = "C020"
    assert library.name == f"C020_{C.LibraryType.BULK_RNA_SEQ.identifier}"
