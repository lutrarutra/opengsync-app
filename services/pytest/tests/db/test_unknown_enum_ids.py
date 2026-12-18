"""Enum ids this opengsync-db version does not know (written by a newer version) give placeholders on DB reads.

Reads (EnumColumn results, get_pandas) are lenient: ExtendedEnum.from_db returns a placeholder member with the real
id. Everything that validates input stays strict: get(), cls(id), as_dict/as_selectable, EnumColumn binds of ints.
"""
import importlib
import logging
import pickle
from dataclasses import fields

import pandas as pd
import pytest
import sqlalchemy as sa

from opengsync_db import SyncSession, models, categories as C, queries as Q
extended_enum_module = importlib.import_module("opengsync_db.categories.ExtendedEnum")  # the package exports the class under the same name
from opengsync_db.categories.ExtendedEnum import ExtendedEnum, UNKNOWN_ICON
from opengsync_db.core.EnumColumn import EnumColumn

from .create_units import create_user, create_seq_request, create_pool, create_library

ENUMS = sorted(
    (cls for cls in (getattr(C, name) for name in C.__all__)
     if isinstance(cls, type) and issubclass(cls, ExtendedEnum) and cls is not ExtendedEnum),
    key=lambda cls: cls.__name__,
)
# AccessLevel is never stored and compared by rank, so it stays strict on reads too
LENIENT_ENUMS = [cls for cls in ENUMS if cls is not C.AccessLevel]


def _unused_id(cls: type[ExtendedEnum], offset: int = 0) -> int:
    return max(m.id for m in cls) + 1000 + offset


@pytest.fixture(autouse=True)
def _fresh_placeholder_cache():
    extended_enum_module._UNKNOWN_MEMBERS.clear()
    yield
    extended_enum_module._UNKNOWN_MEMBERS.clear()


def test_all_enums_collected():
    assert len(ENUMS) >= 40
    assert C.MUXType in ENUMS and C.PoolStatus in ENUMS


# ---------------------------------------------------------------------------------------------------------------
# from_db: known ids
# ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cls", ENUMS, ids=lambda c: c.__name__)
def test_known_ids_give_the_real_member(cls):
    for member in cls:
        assert cls.from_db(member.id) is member
        assert cls.from_db(float(member.id)) is member
        assert cls.from_db(member) is member
        assert not member.is_unknown


def test_from_db_rejects_non_ids():
    with pytest.raises(ValueError):
        C.MUXType.from_db(1.5)
    with pytest.raises(ValueError):
        C.MUXType.from_db("1")
    with pytest.raises(ValueError):
        C.MUXType.from_db(None)


# ---------------------------------------------------------------------------------------------------------------
# from_db: unknown ids
# ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cls", LENIENT_ENUMS, ids=lambda c: c.__name__)
def test_unknown_id_gives_placeholder(cls):
    id = _unused_id(cls)
    p = cls.from_db(id)
    assert isinstance(p, cls) and isinstance(p, int)
    assert p.is_unknown
    assert p.id == id and int(p) == id and p.value == id
    assert p == id and id == p
    assert hash(p) == hash(id)
    assert p.name == f"UNKNOWN_{id}"
    assert p.label == f"Unknown ({id})"
    assert f"Unknown ({id})" in p.display_name
    assert str(p) == repr(p) == f"{cls.__name__}[UNKNOWN_{id}]"
    assert bool(p) is True
    assert p.select_name is not None
    # every dataclass field is an attribute, so templates and helpers that read them do not raise
    for field in fields(cls._db_data_cls):
        assert hasattr(p, field.name), field.name
    # same object on every read, also for float ids (pandas)
    assert cls.from_db(id) is p
    assert cls.from_db(float(id)) is p
    assert cls.from_db(p) is p


@pytest.mark.parametrize("cls", LENIENT_ENUMS, ids=lambda c: c.__name__)
def test_placeholders_never_become_members(cls):
    before = (list(cls), cls.as_dict(), cls.as_selectable(), cls.names(), cls.as_tuples())
    id = _unused_id(cls)
    cls.from_db(id)
    assert (list(cls), cls.as_dict(), cls.as_selectable(), cls.names(), cls.as_tuples()) == before
    assert id not in cls.as_dict()
    assert id not in cls._value2member_map_
    assert id not in cls  # the raw id is not a member value (an instance check would be True, as for any Enum)
    # strict lookups still reject the id after a placeholder exists
    with pytest.raises(ValueError):
        cls.get(id)
    with pytest.raises(ValueError):
        cls.get(float(id))
    with pytest.raises(ValueError):
        cls(id)
    assert cls._missing_(id) is None


@pytest.mark.parametrize("cls", LENIENT_ENUMS, ids=lambda c: c.__name__)
def test_distinct_unknown_ids_give_distinct_placeholders(cls):
    a, b = cls.from_db(_unused_id(cls)), cls.from_db(_unused_id(cls, 1))
    assert a is not b and a != b
    for member in cls:
        assert a != member and member != a


def test_generic_placeholder_field_values():
    p = C.MUXType.from_db(77)
    assert (p.abbreviation, p.mux_columns) == ("?", [])
    s = C.ServiceType.from_db(77)
    # dataclass defaults are used where there are any
    assert (s.platform, s.oligo_multiplexing, s.library_types, s.prep_only) == (None, False, [], False)
    assert s.library_types is not C.ServiceType.from_db(78).library_types  # default_factory, not shared
    st = C.PoolStatus.from_db(77)
    assert (st.icon, st.description) == (UNKNOWN_ICON, "Unknown (77)")
    w = C.ExperimentWorkFlow.from_db(77)
    assert (w.flow_cell_type, w.volume_target_ul, w.combined_lanes) == (None, None, False)
    f = C.FlowCellType.from_db(77)
    assert (f.num_lanes, f.manufacturer) == (None, "?")
    assert C.IndexType.from_db(77).config == []
    assert C.UserRole.from_db(77).insider is False


def test_mux_type_helpers_on_placeholder():
    p = C.MUXType.from_db(6000)
    assert (p.is_on_chip, p.is_oligo, p.is_abc_hash, p.ocm_key) == (False, False, False, None)
    assert p not in C.MUXType.on_chip_types() and p not in C.MUXType.oligo_types()


def test_placeholder_sorts_with_members_and_compares_by_id():
    p = C.PoolStatus.from_db(500)
    ordered = sorted([p, *C.PoolStatus])
    assert ordered[-1] is p
    assert p > max(C.PoolStatus) and p >= 500 and p < 501
    assert p != C.PoolStatus.DRAFT and p != C.MUXType.CUSTOM


def test_placeholder_pickles_to_its_id():
    p = C.PoolStatus.from_db(500)
    assert pickle.loads(pickle.dumps(p)) == 500


def test_overriding_unknown_data():
    class Colour(ExtendedEnum):
        RED = C.EventType._db_data_cls(1, "Red", "#f00")  # EventTypeEnum(id, label, color)

        @classmethod
        def _unknown_data(cls, id):
            return cls._db_data_cls(id, "Some colour", "#888")

    p = Colour.from_db(9)
    assert (p.label, p.color, p.is_unknown) == ("Some colour", "#888", True)


def test_warning_logged_once_per_class_and_id(caplog):
    with caplog.at_level(logging.WARNING, logger="opengsync_db"):
        for _ in range(3):
            C.MUXType.from_db(901)
        C.MUXType.from_db(902)
        C.PoolStatus.from_db(901)
    messages = [r.getMessage() for r in caplog.records if "unknown to this opengsync-db version" in r.getMessage()]
    assert messages == [
        "MUXType id 901 is unknown to this opengsync-db version; upgrade the opengsync-db package.",
        "MUXType id 902 is unknown to this opengsync-db version; upgrade the opengsync-db package.",
        "PoolStatus id 901 is unknown to this opengsync-db version; upgrade the opengsync-db package.",
    ]


def test_access_level_stays_strict_on_reads():
    with pytest.raises(ValueError):
        C.AccessLevel.from_db(1000)
    assert C.AccessLevel.from_db(100) is C.AccessLevel.ADMIN
    with pytest.raises(ValueError):
        EnumColumn(C.AccessLevel).process_result_value(1000, None)


def test_map_series_stays_strict():
    with pytest.raises(ValueError):
        C.PoolStatus.map_series(pd.Series([0, 500]))


# ---------------------------------------------------------------------------------------------------------------
# EnumColumn
# ---------------------------------------------------------------------------------------------------------------

def test_enum_column_reads_leniently_and_binds_strictly():
    col = EnumColumn(C.MUXType)
    p = col.process_result_value(6000, None)
    assert p is C.MUXType.from_db(6000) and p.is_unknown
    assert col.process_result_value(1, None) is C.MUXType.TENX_OLIGO
    assert col.process_result_value(None, None) is None
    # a placeholder writes its real id back, a bare unknown int is still rejected
    assert col.process_bind_param(p, None) == 6000
    assert col.process_bind_param(1, None) == 1
    with pytest.raises(ValueError):
        col.process_bind_param(6000, None)
    with pytest.raises(ValueError):
        col.process_bind_param(C.PoolStatus.from_db(6000), None)  # placeholder of another enum


# ---------------------------------------------------------------------------------------------------------------
# DB round trips
# ---------------------------------------------------------------------------------------------------------------

def _raw(session: SyncSession, sql: str, **params):
    return session.execute(sa.text(sql), params).scalar()


def test_pool_with_unknown_status_loads_and_round_trips(session: SyncSession):
    user = create_user(session)
    pool = create_pool(session, user, create_seq_request(session, user))
    pool_id = pool.id
    session.flush()
    session.execute(sa.text("UPDATE pool SET status_id = 99 WHERE id = :id"), {"id": pool_id})
    session.expire_all()

    pool = session.get_one(Q.pool.select(id=pool_id))
    assert pool.status.is_unknown and pool.status.id == 99
    assert isinstance(pool.status, C.PoolStatus)
    assert (pool.status.label, pool.status.icon) == ("Unknown (99)", UNKNOWN_ICON)
    assert "Unknown (99)" in pool.status.display_name
    assert pool.status not in list(C.PoolStatus)

    # saving another column keeps the unknown id
    pool.name = pool.name + "-renamed"
    session.save(pool)
    session.flush()
    assert _raw(session, "SELECT status_id FROM pool WHERE id = :id", id=pool_id) == 99

    # filtering by a known status does not match it, by the raw id does
    assert session.first(Q.pool.select(id=pool_id, status=C.PoolStatus.DRAFT)) is None
    assert session.first(Q.pool.select(id=pool_id, status=pool.status)) is not None
    assert session.first(sa.select(models.Pool).where(models.Pool.id == pool_id, models.Pool.status == C.PoolStatus.from_db(99))) is not None

    # pandas reads give the same placeholder
    df = session.get_pandas(sa.select(models.Pool.id, models.Pool.status).where(models.Pool.id == pool_id))
    assert df["status"].iloc[0] is C.PoolStatus.from_db(99)

    # a bare unknown int is still rejected on write
    pool.status = 98  # type: ignore[assignment]
    with pytest.raises(sa.exc.StatementError):
        session.flush()
    session.rollback()


def test_library_with_unknown_mux_type_loads_and_round_trips(session: SyncSession):
    user = create_user(session)
    library = create_library(session, user, create_seq_request(session, user))
    library_id = library.id
    session.flush()

    session.expire_all()
    assert session.get_one(Q.library.select(id=library_id)).mux_type is None  # NULL stays None
    assert _raw(session, "SELECT mux_type_id FROM library WHERE id = :id", id=library_id) is None

    session.execute(sa.text("UPDATE library SET mux_type_id = 42 WHERE id = :id"), {"id": library_id})
    session.expire_all()
    library = session.get_one(Q.library.select(id=library_id))
    mux = library.mux_type
    assert mux is not None and mux.is_unknown and mux.id == 42 and isinstance(mux, C.MUXType)
    assert (mux.mux_columns, mux.is_on_chip, mux.ocm_key) == ([], False, None)

    library.sample_name = library.sample_name + "-x"
    session.save(library)
    session.flush()
    assert _raw(session, "SELECT mux_type_id FROM library WHERE id = :id", id=library_id) == 42

    df = session.get_pandas(sa.select(models.Library.id, models.Library.mux_type).where(models.Library.id == library_id))
    assert df["mux_type"].iloc[0] is C.MUXType.from_db(42)

    # known ids and NULLs in the same pandas column
    other = create_library(session, user, create_seq_request(session, user))
    other.mux_type = C.MUXType.TENX_OLIGO
    session.save(other)
    third = create_library(session, user, create_seq_request(session, user))
    session.flush()
    ids = [library_id, other.id, third.id]
    df = session.get_pandas(
        sa.select(models.Library.id, models.Library.mux_type).where(models.Library.id.in_(ids)).order_by(models.Library.id)
    ).set_index("id")
    assert df.loc[library_id, "mux_type"] is C.MUXType.from_db(42)
    assert df.loc[other.id, "mux_type"] is C.MUXType.TENX_OLIGO
    assert df.loc[third.id, "mux_type"] is None
