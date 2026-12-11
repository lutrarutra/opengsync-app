"""A locked pool (loaded on a flow cell or sequenced) keeps its libraries: only admins add or remove them.

``Pool.is_locked``: the pool is SEQUENCED, ARCHIVED or REPOOLED, or its experiment is past DRAFT
(CANCELED excepted). On the pool page, Add Libraries and Remove Library(ies) are admin-only for a
locked pool; an admin uses them to fix a mistake, e.g. a library forgotten in a sequenced pool.
"""
import json

import pytest
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, actions, queries as Q, categories as C

from ..db.create_units import create_experiment, create_library, create_pool, create_seq_request
from ._http import assert_htmx_redirect, delete, get, post_form

WORKFLOW = C.ExperimentWorkFlow.NOVASEQ_6K_S1_STD


class Setup:
    """A DRAFT pool with one library in an experiment, and an unpooled library of the same request."""

    def __init__(self, session: SyncSession, user: models.User, insider: models.User):
        self.session = session
        seq_request = create_seq_request(session, user)
        self.experiment = create_experiment(session, insider, WORKFLOW)
        self.pool = create_pool(session, user, seq_request)
        self.pooled = create_library(session, user, seq_request)
        self.pooled.pool_id = self.pool.id
        self.unpooled = create_library(session, user, seq_request)
        session.flush()
        session.refresh(self.pool)
        actions.link_pool_experiment(session, self.experiment, self.pool)
        session.commit()

    def load(self, status: C.ExperimentStatus = C.ExperimentStatus.LOADED) -> None:
        self.experiment.status = status
        self.session.save(self.experiment, flush=True)
        self.session.commit()

    def pool_of(self, library: models.Library) -> int | None:
        self.session.expire_all()
        return self.session.get_one(Q.library.select(id=library.id)).pool_id


@pytest.fixture
def setup(session: SyncSession, user, insider) -> Setup:
    return Setup(session, user, insider)


@pytest.mark.parametrize("status, locked", [
    (C.ExperimentStatus.DRAFT, False),
    (C.ExperimentStatus.LOADED, True),
    (C.ExperimentStatus.SEQUENCED, True),
    (C.ExperimentStatus.FAILED, True),
    (C.ExperimentStatus.CANCELED, False),
])
def test_experiment_status_locks_pool(session: SyncSession, setup: Setup, status, locked):
    setup.load(status)
    session.expire_all()

    assert session.get_one(Q.pool.select(id=setup.pool.id)).is_locked is locked


@pytest.mark.parametrize("status, locked", [
    (C.PoolStatus.STORED, False),
    (C.PoolStatus.SEQUENCED, True),
    (C.PoolStatus.ARCHIVED, True),
    (C.PoolStatus.REPOOLED, True),
])
def test_pool_status_locks_pool(session: SyncSession, user, status, locked):
    pool = create_pool(session, user, create_seq_request(session, user))
    pool.status = status

    assert pool.is_locked is locked


def _add(client: TestClient, setup: Setup, token: str):
    return post_form(
        client, f"/htmx/actions/select-pool-libraries/{setup.pool.id}",
        {"selected_library_ids": json.dumps([setup.unpooled.id])}, token=token,
    )


def test_insider_cannot_add_libraries_to_locked_pool(client: TestClient, setup: Setup, insider_token: str):
    setup.load()

    assert get(client, f"/htmx/actions/select-pool-libraries/{setup.pool.id}", insider_token).status_code == 403
    assert _add(client, setup, insider_token).status_code == 403
    assert setup.pool_of(setup.unpooled) is None


def test_admin_adds_forgotten_library_to_locked_pool(client: TestClient, setup: Setup, admin_token: str):
    setup.load()

    assert_htmx_redirect(_add(client, setup, admin_token), f"/pools/{setup.pool.id}")
    assert setup.pool_of(setup.unpooled) == setup.pool.id


def test_insider_adds_libraries_to_open_pool(client: TestClient, setup: Setup, insider_token: str):
    assert_htmx_redirect(_add(client, setup, insider_token), f"/pools/{setup.pool.id}")
    assert setup.pool_of(setup.unpooled) == setup.pool.id


def test_insider_cannot_remove_library_from_locked_draft_pool(client: TestClient, setup: Setup, insider_token: str):
    """The pool is still DRAFT, but its experiment is loaded."""
    setup.load()

    response = delete(client, f"/htmx/pools/{setup.pool.id}/remove-library/{setup.pooled.id}", insider_token, htmx=True)
    assert response.status_code == 403
    response = delete(client, f"/htmx/pools/{setup.pool.id}/remove-libraries", insider_token, htmx=True)
    assert response.status_code == 403
    assert setup.pool_of(setup.pooled) == setup.pool.id


def test_admin_removes_library_from_locked_pool(client: TestClient, setup: Setup, admin_token: str):
    setup.load()

    response = delete(client, f"/htmx/pools/{setup.pool.id}/remove-library/{setup.pooled.id}", admin_token, htmx=True)

    assert response.status_code == 204, response.text
    assert setup.pool_of(setup.pooled) is None


def test_insider_removes_library_from_open_draft_pool(client: TestClient, setup: Setup, insider_token: str):
    response = delete(client, f"/htmx/pools/{setup.pool.id}/remove-library/{setup.pooled.id}", insider_token, htmx=True)

    assert response.status_code == 204, response.text
    assert setup.pool_of(setup.pooled) is None
