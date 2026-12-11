import functools
import os
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import sqlalchemy as sa
from pydantic import SecretStr

from sqlalchemy import orm

from opengsync_db import SyncDBHandler, SyncSession, queries as Q, models
from opengsync_db.models.Base import Base
from opengsync_db.categories import UserRole

PASSWORD = "testpassword"

# A few of the organisms the sample_organism migration seeds (create_all does not run migrations)
SEED_ORGANISMS = [
    dict(name="Human", scientific_name="Homo sapiens", tax_id=9606, aliases=["hs", "hg38", "GRCh38"]),
    dict(name="Mouse", scientific_name="Mus musculus", tax_id=10090, aliases=["mm", "mm10", "GRCm39"]),
    dict(name="Metagenome", tax_id=256318, aliases=["metatranscriptome"]),
]
# Minimum bcrypt cost. Verification uses the cost embedded in the hash, so this also keeps
# logins fast; the production default (12) costs ~250ms per hash or check.
BCRYPT_ROUNDS = 4

_PG = dict(user="admin", password="password", host="postgres", port=5434)


@pytest.fixture(scope="session")  # type: ignore[attr-defined]
def _admin_engine():
    engine = sa.create_engine(SyncDBHandler.AdminURL(**_PG, db="postgres"), isolation_level="AUTOCOMMIT")
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")  # type: ignore[attr-defined]
def _template_db(_admin_engine: sa.Engine):
    """Schema built once per session; each test clones it instead of running create_all."""
    name = f"template{uuid.uuid4().hex}"
    with _admin_engine.connect() as conn:
        conn.execute(sa.text(f"CREATE DATABASE {name}"))

    engine = sa.create_engine(SyncDBHandler.AdminURL(**_PG, db=name))
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        Base.metadata.create_all(conn)
    with orm.Session(engine) as seed_session, seed_session.begin():
        for organism in SEED_ORGANISMS:
            seed_session.add(Q.organism.create(**organism, verified=True))
    # CREATE DATABASE ... TEMPLATE refuses to copy a database that has open connections.
    engine.dispose()

    yield name
    with _admin_engine.connect() as conn:
        conn.execute(sa.text(f"DROP DATABASE {name} WITH (FORCE)"))


@pytest.fixture(scope="function")  # type: ignore[attr-defined]
def _db_handler(_admin_engine: sa.Engine, _template_db: str):
    db_name = f"db{uuid.uuid4().hex}"
    with _admin_engine.connect() as conn:
        conn.execute(sa.text(f"CREATE DATABASE {db_name} TEMPLATE {_template_db}"))

    # Sessions the app opens are strict: every status change must run in a declared operation
    # (opengsync_db.transitions). Test setup sets statuses directly, so the fixture session only records.
    db = SyncDBHandler(auto_open=False, expire_on_commit=False, auto_commit=True, session_info={"transitions.mode": "strict"})
    db.connect(**_PG, db=db_name)
    db.open_session()
    db.session.info["transitions.mode"] = "record"
    try:
        yield db
    finally:
        try:
            db.close()
        finally:
            # PGDATA is on tmpfs in compose.test.yaml, so leftover databases eat RAM.
            with _admin_engine.connect() as conn:
                conn.execute(sa.text(f"DROP DATABASE {db_name} WITH (FORCE)"))


@pytest.fixture(scope="function")  # type: ignore[attr-defined]
def session(_db_handler: SyncDBHandler) -> SyncSession:
    return _db_handler.session


def _ensure_backend_on_path() -> None:
    try:
        import server  # noqa: F401
        return
    except ImportError:
        pass
    candidates = [
        Path("/app/services/backend"),
        Path(__file__).resolve().parents[2] / "backend",
    ]
    for path in candidates:
        if (path / "server").is_dir():
            sys.path.insert(0, str(path))
            return


def _ensure_app_dirs() -> None:
    for directory in ("/static", "/templates", "/logs"):
        try:
            Path(directory).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def _inject_test_app_config() -> None:
    from server.core.config import (
        settings, AppConfig, Personalization, DBConfig, SchedulerConfig,
    )

    try:
        settings.app_config
    except RuntimeError:
        settings.inject_app_config(AppConfig(
            personalization=Personalization(organization="Test Org", email="test@example.com"),
            db=DBConfig(lab_protocol_start_number=1),
            app_root="/app",
            media_folder="/media",
            uploads_folder="/uploads",
            app_data_folder="/app-data",
            share_root="/share",
            static_folder="/static",
            template_folder="/templates",
            log_folder="/logs",
            illumina_run_folder="/illumina",
            scheduler=SchedulerConfig(
                upload_folder_file_age_days=7,
                upload_folder_clean_schedule="0 0 * * *",
                rf_scan_interval_min=60,
                status_update_interval_min=60,
            ),
        ))
    if not settings.SECRET_KEY:
        settings.SECRET_KEY = SecretStr("test-secret-key-for-pytest")


class FakeMailer:
    """In-memory mail transport used by HTTP tests instead of SMTP."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.sent: list[dict[str, object]] = []
        self.welcome_back: list[str] = []
        self.registration: list[tuple[str, str]] = []
        self.password_reset: list[tuple[str, str]] = []
        self.activation: list[tuple[str, str]] = []

    def _record(self, method: str, *args, **kwargs) -> None:
        if self.fail:
            raise RuntimeError("smtp down")
        self.sent.append({"method": method, "args": args, "kwargs": kwargs})

    def send_welcome_back(self, recipient_email: str) -> None:
        self._record("send_welcome_back", recipient_email)
        self.welcome_back.append(recipient_email)

    def send_registration(self, recipient_email: str, verification_link) -> None:
        self._record("send_registration", recipient_email, verification_link)
        self.registration.append((recipient_email, str(verification_link)))

    def send_password_reset(self, recipient_email: str, reset_link) -> None:
        self._record("send_password_reset", recipient_email, reset_link)
        self.password_reset.append((recipient_email, str(reset_link)))

    def send_activation(self, recipient_email: str, activation_link) -> None:
        self._record("send_activation", recipient_email, activation_link)
        self.activation.append((recipient_email, str(activation_link)))

    def __getattr__(self, name: str):
        """Record other Mailer.send_* methods without making SMTP calls."""
        if not name.startswith("send_"):
            raise AttributeError(name)

        def record(*args, **kwargs):
            self._record(name, *args, **kwargs)

        return record


@pytest.fixture
def fake_mailer(client):
    """Recording in-memory mail transport for a single test."""
    mailer = FakeMailer()
    client.app.state.mailer = mailer
    return mailer


@pytest.fixture(scope="function")  # type: ignore[attr-defined]
def client(_db_handler: SyncDBHandler):
    """FastAPI TestClient bound to the per-test database."""
    _ensure_app_dirs()
    _ensure_backend_on_path()
    _inject_test_app_config()

    from fastapi.testclient import TestClient

    from server.main import app
    from server.core import config, redis, secrets, templates

    @asynccontextmanager
    async def test_lifespan(app_):
        app_.state.db_handler = _db_handler
        app_.state.mailer = FakeMailer()
        # Tests flush Redis, so each xdist worker (gw0, gw1, ...) gets its own Redis database.
        worker = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw"))
        app_.state.redis_pool = redis.create_pool(f"{config.settings.REDIS_URL}/{worker}")
        app_.state.bcrypt = secrets.BcryptCompat(rounds=BCRYPT_ROUNDS)
        templates.j2.env.globals["contact_email"] = config.settings.app_config.personalization.email
        templates.j2.env.globals["organization_name"] = config.settings.app_config.personalization.organization
        templates.j2.env.globals["sample_submission_windows"] = config.settings.app_config.sample_submission_windows
        yield
        app_.state.redis_pool.disconnect()

    original_lifespan = app.router.lifespan_context
    app.router.lifespan_context = test_lifespan
    try:
        with TestClient(app) as test_client:
            from redis import Redis
            Redis(connection_pool=test_client.app.state.redis_pool).flushdb()
            yield test_client
            Redis(connection_pool=test_client.app.state.redis_pool).flushdb()
    finally:
        app.router.lifespan_context = original_lifespan


@functools.cache
def _password_hash() -> str:
    from server.core.secrets import BcryptCompat
    return BcryptCompat(rounds=BCRYPT_ROUNDS).generate_password_hash(PASSWORD)


def _create_test_user(session: SyncSession, *, email: str, role: UserRole):
    user = session.save(Q.user.create(
        email=email,
        hashed_password=_password_hash(),
        first_name="Test",
        last_name=role.name.title(),
        role=role,
    ), flush=True)
    session.commit()
    return user


def _login_token(user) -> str:
    from server.core import config, secrets
    if not config.settings.SECRET_KEY:
        config.settings.SECRET_KEY = SecretStr("test-secret-key-for-pytest")
    return secrets.create_login_token(user)


@pytest.fixture  # type: ignore[attr-defined]
def vienna(monkeypatch):
    """Pin the app timezone to Europe/Vienna (CET = UTC+1, CEST = UTC+2) so tests can assert concrete
    local times. Patches the single source, opengsync_db.TIMEZONE, which settings.TIMEZONE returns."""
    from zoneinfo import ZoneInfo
    import opengsync_db

    tz = ZoneInfo("Europe/Vienna")
    monkeypatch.setattr(opengsync_db, "TIMEZONE", tz)
    monkeypatch.setattr(opengsync_db, "TIMEZONE_NAME", "Europe/Vienna")
    return tz


@pytest.fixture  # type: ignore[attr-defined]
def user(session: SyncSession):
    _ensure_backend_on_path()
    return _create_test_user(session, email="user@example.com", role=UserRole.CLIENT)


@pytest.fixture  # type: ignore[attr-defined]
def user_2(session: SyncSession):
    _ensure_backend_on_path()
    return _create_test_user(session, email="user2@example.com", role=UserRole.CLIENT)


@pytest.fixture  # type: ignore[attr-defined]
def insider(session: SyncSession):
    _ensure_backend_on_path()
    return _create_test_user(session, email="insider@example.com", role=UserRole.TECHNICIAN)


@pytest.fixture  # type: ignore[attr-defined]
def admin(session: SyncSession):
    _ensure_backend_on_path()
    return _create_test_user(session, email="admin@example.com", role=UserRole.ADMIN)


@pytest.fixture  # type: ignore[attr-defined]
def bioinformatician(session: SyncSession):
    _ensure_backend_on_path()
    return _create_test_user(session, email="bioinformatician@example.com", role=UserRole.BIOINFORMATICIAN)


@pytest.fixture  # type: ignore[attr-defined]
def user_token(client, user) -> str:
    return _login_token(user)


@pytest.fixture  # type: ignore[attr-defined]
def user_2_token(client, user_2) -> str:
    return _login_token(user_2)


@pytest.fixture  # type: ignore[attr-defined]
def insider_token(client, insider) -> str:
    return _login_token(insider)


@pytest.fixture  # type: ignore[attr-defined]
def admin_token(client, admin) -> str:
    return _login_token(admin)


@pytest.fixture  # type: ignore[attr-defined]
def bioinformatician_token(client, bioinformatician) -> str:
    return _login_token(bioinformatician)


@pytest.fixture  # type: ignore[attr-defined]
def deactivated_user(session: SyncSession):
    _ensure_backend_on_path()
    return _create_test_user(session, email="deactivated@example.com", role=UserRole.DEACTIVATED)


@pytest.fixture  # type: ignore[attr-defined]
def temporary_user(session: SyncSession):
    _ensure_backend_on_path()
    return _create_test_user(session, email="temporary@example.com", role=UserRole.TEMPORARY)
