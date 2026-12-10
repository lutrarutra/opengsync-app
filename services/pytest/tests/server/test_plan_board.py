"""Planning board (Design page): cards (pool designs) and flow cell plans, the experiment made from a plan, and the
lock on experiments.

The board writes only pool designs and flow cell designs; real records change only through the platform's own
actions (Store Samples, "Select pools", lane buttons) and only where the board offers them. Once a plan is an
experiment it is locked on the board: only notes and to-dos are still added there.
"""

import pytest
import sqlalchemy as sa

from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, queries as Q, categories as C

from ..db.create_units import create_experiment, create_library, create_pool, create_protocol, create_seq_request, create_sequencer
from ._http import assert_flash, assert_htmx_redirect, delete, get, post_form

from server.core import plan_board

BOARD = "/htmx/plan_board"
CREATE_EXPERIMENT = "/htmx/experiments/create"
SHARED = C.ExperimentWorkFlow.NOVASEQ_6K_S4_STD   # every pool on every lane (4 lanes)
SEPARATE = C.ExperimentWorkFlow.NOVASEQ_6K_S4_XP  # each pool on the lanes picked for it


def _pool(session: SyncSession, user: models.User, status: C.PoolStatus = C.PoolStatus.STORED, reads: float = 400) -> models.Pool:
    pool = create_pool(session, user, create_seq_request(session, user))
    pool.status = status
    pool.num_m_reads_requested = reads
    session.save(pool, flush=True)
    return pool


def _plan(session: SyncSession, workflow: C.ExperimentWorkFlow | None = None, name: str = "FC plan") -> models.FlowCellDesign:
    plan = Q.flow_cell_design.create(name=name)
    if workflow is not None:
        plan.stored_flow_cell_type = workflow.flow_cell_type
        plan.shared_lanes = workflow.combined_lanes
    return session.save(plan, flush=True)


def _card(session: SyncSession, plan: models.FlowCellDesign | None = None, pool: models.Pool | None = None,
          name: str = "design pool", lanes: list[int] | None = None) -> models.PoolDesign:
    design = models.PoolDesign(name=pool.name if pool is not None else name, pool_id=pool.id if pool is not None else None,
                               flow_cell_design_id=plan.id if plan is not None else None, lanes=lanes, num_m_requested_reads=100)
    return session.save(design, flush=True)


def _reload(session: SyncSession, obj):
    session.expire_all()
    return session.get(type(obj), obj.id)


def _gone(session: SyncSession, model, id: int) -> bool:
    session.expire_all()
    return session.scalar(sa.select(sa.func.count()).select_from(model).where(model.id == id)) == 0


def _card_of(session: SyncSession, pool: models.Pool) -> models.PoolDesign | None:
    session.expire_all()
    return session.first(Q.pool_design.select().where(models.PoolDesign.pool_id == pool.id))


def _experiment_payload(name: str, workflow: C.ExperimentWorkFlow, sequencer_id: int, operator_id: int, **extra) -> dict[str, str]:
    return {
        "name": name, "workflow": str(workflow.id), "sequencer": str(sequencer_id), "operator": str(operator_id),
        "status": str(C.ExperimentStatus.DRAFT.id), "r1_cycles": "151", "i1_cycles": "8", "i2_cycles": "8", "r2_cycles": "151",
        **{key: str(value) for key, value in extra.items()},
    }


def _commit(session: SyncSession) -> None:
    session.commit()
    session.expire_all()


# ── the board ────────────────────────────────────────────────────────────────

def test_board_renders_pools_and_plans(client: TestClient, session: SyncSession, insider, insider_token: str):
    pool = _pool(session, insider)
    plan = _plan(session, SEPARATE, name="Tuesday S4")
    _card(session, plan, name="talked-about pool")
    _commit(session)

    response = get(client, f"{BOARD}/board", insider_token, htmx=True)

    assert response.status_code == 200, response.text
    for text in (pool.name, "Tuesday S4", "talked-about pool"):
        assert text in response.text


def test_board_is_for_insiders_only(client: TestClient, user_token: str):
    assert get(client, f"{BOARD}/board", user_token, htmx=True).status_code == 403


def test_quick_add_makes_a_design_pool(client: TestClient, session: SyncSession, insider_token: str):
    response = post_form(client, f"{BOARD}/quick-add", {"name": "heard of", "num_m_requested_reads": "250", "cycles": "151-8-8-151"}, insider_token, htmx=True)

    assert response.status_code == 200, response.text
    design = session.first(Q.pool_design.select().where(models.PoolDesign.name == "heard of"))
    assert design is not None and design.pool_id is None and design.flow_cell_design_id is None
    assert design.num_m_requested_reads == 250
    assert (design.cycles_r1, design.cycles_i1, design.cycles_i2, design.cycles_r2) == (151, 8, 8, 151)


def test_quick_add_without_a_name_is_refused(client: TestClient, session: SyncSession, insider_token: str):
    before = session.count(Q.pool_design.select())
    response = post_form(client, f"{BOARD}/quick-add", {"name": "  "}, insider_token, htmx=True)

    assert response.status_code == 204  # answered in place: what was typed stays
    assert_flash(response, "Give it a name", "error")
    assert session.count(Q.pool_design.select()) == before


def test_lims_pool_dropped_on_new_flow_cell_gets_a_card_and_a_plan(client: TestClient, session: SyncSession, insider, insider_token: str):
    pool = _pool(session, insider)
    _commit(session)
    assert _card_of(session, pool) is None  # a LIMS pool has no card until something is planned for it

    response = post_form(client, f"{BOARD}/drop", {}, insider_token, params={"item": "pool", "item_id": pool.id, "target": "new"}, htmx=True)

    assert response.status_code == 200, response.text
    card = _card_of(session, pool)
    assert card is not None and card.flow_cell_design is not None
    assert card.flow_cell_design.experiment_id is None
    pool = _reload(session, pool)
    assert pool.experiment_id is None and pool.status == C.PoolStatus.STORED  # the pool itself is not changed


def test_card_moves_between_plans_and_back(client: TestClient, session: SyncSession, insider_token: str):
    first, second = _plan(session, SEPARATE, "first"), _plan(session, SEPARATE, "second")
    card = _card(session, first, lanes=[1, 2])
    _commit(session)

    response = post_form(client, f"{BOARD}/drop", {}, insider_token, params={"item": "design", "item_id": card.id, "target": "plan", "target_id": second.id}, htmx=True)
    assert response.status_code == 200, response.text
    card = _reload(session, card)
    assert card.flow_cell_design_id == second.id
    assert card.lanes is None  # lanes were those of the other flow cell

    response = post_form(client, f"{BOARD}/drop", {}, insider_token, params={"item": "design", "item_id": card.id, "target": "pools"}, htmx=True)
    assert response.status_code == 200, response.text
    assert _reload(session, card).flow_cell_design_id is None


def test_drop_on_archived_plan_is_refused(client: TestClient, session: SyncSession, insider_token: str):
    plan = _plan(session)
    plan.task_status = C.TaskStatus.ARCHIVED
    card = _card(session)
    _commit(session)

    response = post_form(client, f"{BOARD}/drop", {}, insider_token, params={"item": "design", "item_id": card.id, "target": "plan", "target_id": plan.id}, htmx=True)

    assert response.status_code == 400
    assert _reload(session, card).flow_cell_design_id is None


def test_toggle_lane_on_plan_with_separate_lanes(client: TestClient, session: SyncSession, insider_token: str):
    plan = _plan(session, SEPARATE)
    card = _card(session, plan)
    _commit(session)

    assert post_form(client, f"{BOARD}/toggle-lane", {}, insider_token, params={"pool_design_id": card.id, "lane": 3}, htmx=True).status_code == 200
    assert _reload(session, card).lanes == [3]
    assert post_form(client, f"{BOARD}/toggle-lane", {}, insider_token, params={"pool_design_id": card.id, "lane": 3}, htmx=True).status_code == 200
    assert _reload(session, card).lanes is None
    # S4 has 4 lanes
    assert post_form(client, f"{BOARD}/toggle-lane", {}, insider_token, params={"pool_design_id": card.id, "lane": 5}, htmx=True).status_code == 400


def test_toggle_lane_on_shared_lanes_is_refused(client: TestClient, session: SyncSession, insider_token: str):
    plan = _plan(session, SHARED)
    card = _card(session, plan)
    _commit(session)

    assert post_form(client, f"{BOARD}/toggle-lane", {}, insider_token, params={"pool_design_id": card.id, "lane": 1}, htmx=True).status_code == 400


def test_lane_pools_save_writes_planned_lanes(client: TestClient, session: SyncSession, insider_token: str):
    plan = _plan(session, SEPARATE)
    a, b = _card(session, plan, name="a"), _card(session, plan, name="b")
    _commit(session)

    form = {f"pool:{a.id}": "1", f"lane:{a.id}:1": "on", f"lane:{a.id}:2": "on", f"pool:{b.id}": "1", f"lane:{b.id}:4": "on"}
    response = post_form(client, f"{BOARD}/lane-pools/save", form, insider_token, params={"flow_cell_design_id": plan.id}, htmx=True)

    assert response.status_code == 200, response.text
    assert _reload(session, a).lanes == [1, 2]
    assert _reload(session, b).lanes == [4]


def test_deleting_a_plan_puts_its_cards_back(client: TestClient, session: SyncSession, insider_token: str):
    plan = _plan(session, SEPARATE)
    card = _card(session, plan, lanes=[1])
    plan_id = plan.id
    _commit(session)

    response = delete(client, f"{BOARD}/plan", insider_token, htmx=True, params={"flow_cell_design_id": plan_id})

    assert response.status_code == 200, response.text
    card = _reload(session, card)
    assert card.flow_cell_design_id is None and card.lanes is None
    assert _gone(session, models.FlowCellDesign, plan_id)


def test_notes_and_todos_on_a_card(client: TestClient, session: SyncSession, insider_token: str):
    card = _card(session)
    _commit(session)

    assert post_form(client, f"{BOARD}/add-entry", {"text": "call the PI"}, insider_token, params={"pool_design_id": card.id}, htmx=True).status_code == 200
    assert post_form(client, f"{BOARD}/add-entry", {"text": "check Qubit", "checkable": "on"}, insider_token, params={"pool_design_id": card.id}, htmx=True).status_code == 200
    entries = {e.text: e for e in _reload(session, card).entries}
    assert entries["call the PI"].task_status is None
    assert entries["check Qubit"].task_status == C.TaskStatus.DRAFT

    todo = entries["check Qubit"]
    assert post_form(client, f"{BOARD}/toggle-entry", {}, insider_token, params={"entry_id": todo.id}, htmx=True).status_code == 200
    assert _reload(session, todo).task_status == C.TaskStatus.COMPLETED
    # a note cannot be ticked off
    assert post_form(client, f"{BOARD}/toggle-entry", {}, insider_token, params={"entry_id": entries["call the PI"].id}, htmx=True).status_code == 400


# ── linking a design pool to a LIMS pool, storing an arrived pool ────────────

def test_linking_a_design_pool_takes_the_pools_name_and_keeps_its_plan(client: TestClient, session: SyncSession, insider, insider_token: str):
    plan = _plan(session, SEPARATE)
    card = _card(session, plan, name="heard of", lanes=[2])
    pool = _pool(session, insider)
    _commit(session)

    response = post_form(client, f"{BOARD}/link-pool", {}, insider_token, params={"pool_design_id": card.id, "pool_id": pool.id}, htmx=True)

    assert response.status_code == 200, response.text
    card = _reload(session, card)
    assert card.pool_id == pool.id and card.name == pool.name[:card.__class__.name.type.length]
    assert card.flow_cell_design_id == plan.id and card.lanes == [2]
    assert _reload(session, pool).experiment_id is None  # the pool itself is not changed


def test_linking_merges_the_pools_own_card(client: TestClient, session: SyncSession, insider, insider_token: str):
    pool = _pool(session, insider)
    card = _card(session, name="heard of")
    pools_card = _card(session, pool=pool)
    session.add(models.TODOComment(text="arrives Friday", author_id=insider.id, pool_design_id=pools_card.id))
    pools_card_id = pools_card.id
    _commit(session)

    response = post_form(client, f"{BOARD}/link-pool", {}, insider_token, params={"pool_design_id": card.id, "pool_id": pool.id}, htmx=True)

    assert response.status_code == 200, response.text
    assert _gone(session, models.PoolDesign, pools_card_id)
    card = _reload(session, card)
    assert card.pool_id == pool.id
    assert [e.text for e in card.entries] == ["arrives Friday"]


def test_linking_to_a_pool_on_an_experiment_is_refused(client: TestClient, session: SyncSession, insider, insider_token: str):
    experiment = create_experiment(session, insider, SHARED)
    pool = _pool(session, insider)
    pool.experiment_id = experiment.id
    card = _card(session, name="heard of")
    _commit(session)

    response = post_form(client, f"{BOARD}/link-pool", {}, insider_token, params={"pool_design_id": card.id, "pool_id": pool.id}, htmx=True)

    assert response.status_code == 400
    assert _reload(session, card).pool_id is None


def test_store_pool_marks_an_accepted_pool_stored(client: TestClient, session: SyncSession, insider, insider_token: str):
    pool = _pool(session, insider, status=C.PoolStatus.ACCEPTED)
    _commit(session)

    response = post_form(client, f"{BOARD}/store-pool", {}, insider_token, params={"pool_id": pool.id}, htmx=True)

    assert response.status_code == 200, response.text
    pool = _reload(session, pool)
    assert pool.status == C.PoolStatus.STORED and pool.timestamp_stored_utc is not None


@pytest.mark.parametrize("status", [C.PoolStatus.DRAFT, C.PoolStatus.STORED])
def test_store_pool_takes_only_accepted_pools(client: TestClient, session: SyncSession, insider, insider_token: str, status: C.PoolStatus):
    pool = _pool(session, insider, status=status)
    _commit(session)

    assert post_form(client, f"{BOARD}/store-pool", {}, insider_token, params={"pool_id": pool.id}, htmx=True).status_code == 400
    assert _reload(session, pool).status == status


# ── an experiment from a plan ────────────────────────────────────────────────

def test_create_form_is_prefilled_from_the_plan(client: TestClient, session: SyncSession, insider, insider_token: str):
    plan = _plan(session, SEPARATE, name="Tuesday S4")
    _card(session, plan, pool=_pool(session, insider))
    _commit(session)

    response = get(client, CREATE_EXPERIMENT, insider_token, htmx=True, params={"flow_cell_design_id": plan.id})

    assert response.status_code == 200, response.text
    assert 'value="Tuesday S4"' in response.text
    assert f"flow_cell_design_id={plan.id}" in response.text  # posts back to the plan


def test_create_form_lists_only_open_plans(client: TestClient, session: SyncSession, insider, insider_token: str):
    open_plan = _plan(session, name="still a plan")
    done = _plan(session, name="already experiment")
    done.experiment_id = create_experiment(session, insider, SHARED).id
    _commit(session)

    response = get(client, CREATE_EXPERIMENT, insider_token, htmx=True)

    assert response.status_code == 200, response.text
    assert open_plan.name in response.text
    assert "already experiment" not in response.text


def test_plan_with_design_pools_cannot_become_an_experiment(client: TestClient, session: SyncSession, insider, insider_token: str):
    plan = _plan(session, SHARED)
    _card(session, plan, pool=_pool(session, insider))
    _card(session, plan, name="only talked about")
    sequencer = create_sequencer(session)
    _commit(session)
    before = session.count(Q.experiment.select())

    assert get(client, CREATE_EXPERIMENT, insider_token, htmx=True, params={"flow_cell_design_id": plan.id}).status_code == 400
    response = post_form(client, CREATE_EXPERIMENT, _experiment_payload("BLOCKED", SHARED, sequencer.id, insider.id),
                         insider_token, params={"flow_cell_design_id": plan.id}, htmx=True)

    assert response.status_code == 400
    assert_flash(response, "only talked about")
    assert session.count(Q.experiment.select()) == before
    assert _reload(session, plan).experiment_id is None


def test_plan_that_is_an_experiment_cannot_become_another(client: TestClient, session: SyncSession, insider, insider_token: str):
    plan = _plan(session)
    plan.experiment_id = create_experiment(session, insider, SHARED).id
    sequencer = create_sequencer(session)
    _commit(session)

    response = post_form(client, CREATE_EXPERIMENT, _experiment_payload("TWICE", SHARED, sequencer.id, insider.id),
                         insider_token, params={"flow_cell_design_id": plan.id}, htmx=True)

    assert response.status_code == 400
    assert session.first(Q.experiment.select(name="TWICE")) is None


def test_experiment_from_plan_with_shared_lanes(client: TestClient, session: SyncSession, insider, insider_token: str):
    plan = _plan(session, SHARED)
    pools = [_pool(session, insider, status=status) for status in (C.PoolStatus.STORED, C.PoolStatus.DRAFT)]
    cards = [_card(session, plan, pool=pool) for pool in pools]
    sequencer = create_sequencer(session)
    _commit(session)

    response = post_form(client, CREATE_EXPERIMENT, _experiment_payload("FROMPLAN", SHARED, sequencer.id, insider.id),
                         insider_token, params={"flow_cell_design_id": plan.id}, htmx=True)

    assert_htmx_redirect(response, "/experiments/")
    experiment = session.first(Q.experiment.select(name="FROMPLAN"))
    assert experiment is not None
    plan = _reload(session, plan)
    assert plan.experiment_id == experiment.id and plan.shared_lanes is True
    assert plan.stored_flow_cell_type == SHARED.flow_cell_type
    for pool, card in zip(pools, cards):
        pool = _reload(session, pool)
        assert pool.experiment_id == experiment.id  # any LIMS pool joins, a Draft one too
        assert sorted(link.lane_num for link in pool.lane_links) == [1, 2, 3, 4]
        assert _reload(session, card).flow_cell_design_id == plan.id  # the card stays on its (now locked) plan


def test_experiment_from_plan_with_separate_lanes_uses_the_planned_lanes(client: TestClient, session: SyncSession, insider, insider_token: str):
    plan = _plan(session, SEPARATE)
    on_two, on_none = _pool(session, insider), _pool(session, insider)
    _card(session, plan, pool=on_two, lanes=[2, 3])
    _card(session, plan, pool=on_none)
    sequencer = create_sequencer(session)
    _commit(session)

    response = post_form(client, CREATE_EXPERIMENT, _experiment_payload("XPPLAN", SEPARATE, sequencer.id, insider.id),
                         insider_token, params={"flow_cell_design_id": plan.id}, htmx=True)

    assert_htmx_redirect(response, "/experiments/")
    experiment = session.first(Q.experiment.select(name="XPPLAN"))
    assert experiment is not None
    on_two, on_none = _reload(session, on_two), _reload(session, on_none)
    assert on_two.experiment_id == experiment.id and sorted(link.lane_num for link in on_two.lane_links) == [2, 3]
    assert on_none.experiment_id == experiment.id and on_none.lane_links == []


def test_experiment_preview_writes_nothing(client: TestClient, session: SyncSession, insider, insider_token: str):
    plan = _plan(session, SEPARATE)
    pool = _pool(session, insider)
    _card(session, plan, pool=pool, lanes=[1])
    _commit(session)

    response = get(client, f"{BOARD}/experiment-preview", insider_token, htmx=True, params={"flow_cell_design_id": plan.id, "workflow": SEPARATE.id})

    assert response.status_code == 200, response.text
    assert pool.name in response.text
    assert _reload(session, pool).experiment_id is None
    assert _reload(session, plan).experiment_id is None


# ── experiments are locked on the board ──────────────────────────────────────

@pytest.fixture
def locked(client: TestClient, session: SyncSession, insider, insider_token: str):
    """A plan that has become a Draft experiment (with separate lanes), with one LIMS pool on it."""
    plan = _plan(session, SEPARATE, name="LOCKED")
    pool = _pool(session, insider)
    card = _card(session, plan, pool=pool, lanes=[1])
    sequencer = create_sequencer(session)
    _commit(session)
    response = post_form(client, CREATE_EXPERIMENT, _experiment_payload("LOCKED", SEPARATE, sequencer.id, insider.id),
                         insider_token, params={"flow_cell_design_id": plan.id}, htmx=True)
    assert_htmx_redirect(response, "/experiments/")
    experiment = session.first(Q.experiment.select(name="LOCKED"))
    assert experiment is not None
    return plan, card, pool, experiment


@pytest.mark.parametrize("change", [
    "drop to pools", "drop on other plan", "toggle lane", "details", "hold", "date", "rename", "workflow", "delete plan",
    "delete card", "lane pools", "reorder",
])
def test_experiment_is_locked_on_the_board(client: TestClient, session: SyncSession, insider_token: str, locked, change: str):
    plan, card, pool, experiment = locked
    other = _plan(session, SEPARATE, name="other")
    _commit(session)
    requests = {
        "drop to pools": ("post", "drop", {}, {"item": "design", "item_id": card.id, "target": "pools"}),
        "drop on other plan": ("post", "drop", {}, {"item": "design", "item_id": card.id, "target": "plan", "target_id": other.id}),
        "toggle lane": ("post", "toggle-lane", {}, {"pool_design_id": card.id, "lane": 2}),
        "details": ("post", "set-details", {"name": "renamed"}, {"pool_design_id": card.id}),
        "hold": ("post", "set-hold", {"hold_reason": "wait"}, {"pool_design_id": card.id}),
        "date": ("post", "set-date", {"expected_date": "2030-01-01"}, {"pool_design_id": card.id}),
        "rename": ("post", "plan/rename", {"name": "renamed"}, {"flow_cell_design_id": plan.id}),
        "workflow": ("post", "plan/workflow", {"workflow": str(C.ExperimentWorkFlow.NOVASEQ_6K_SP_XP.id)}, {"flow_cell_design_id": plan.id}),
        "delete plan": ("delete", "plan", None, {"flow_cell_design_id": plan.id}),
        "delete card": ("delete", "delete", None, {"pool_design_id": card.id}),
        "lane pools": ("post", "lane-pools/save", {f"pool:{card.id}": "1", f"lane:{card.id}:4": "on"}, {"flow_cell_design_id": plan.id}),
        "reorder": ("post", "reorder", {}, {"target": "plan", "target_id": plan.id, "order": f"design:{card.id}"}),
    }
    method, path, form, params = requests[change]
    if method == "post":
        response = post_form(client, f"{BOARD}/{path}", form or {}, insider_token, params=params, htmx=True)
    else:
        response = delete(client, f"{BOARD}/{path}", insider_token, htmx=True, params=params)

    assert response.status_code == 400, response.text
    card, plan, pool = _reload(session, card), _reload(session, plan), _reload(session, pool)
    assert card is not None and card.flow_cell_design_id == plan.id and card.name == pool.name[:card.__class__.name.type.length]
    assert card.hold_reason is None and card.expected_date is None
    assert plan.name == "LOCKED" and plan.experiment_id == experiment.id
    assert pool.experiment_id == experiment.id and sorted(link.lane_num for link in pool.lane_links) == [1]


def test_locked_experiment_still_takes_notes_and_todos(client: TestClient, session: SyncSession, insider_token: str, locked):
    plan, card, _, _ = locked

    response = post_form(client, f"{BOARD}/add-entry", {"text": "load Thursday", "checkable": "on"}, insider_token, params={"pool_design_id": card.id}, htmx=True)
    assert response.status_code == 200, response.text
    response = post_form(client, f"{BOARD}/plan/add-entry", {"text": "PhiX 1%"}, insider_token, params={"flow_cell_design_id": plan.id}, htmx=True)
    assert response.status_code == 200, response.text

    assert [e.text for e in _reload(session, card).entries] == ["load Thursday"]
    assert [e.text for e in _reload(session, plan).entries] == ["PhiX 1%"]


def test_lane_pools_of_the_experiment_open_from_its_experiment_page_only(client: TestClient, session: SyncSession, insider_token: str, locked):
    _, card, pool, experiment = locked

    assert get(client, f"{BOARD}/lane-pools", insider_token, htmx=True, params={"experiment_id": experiment.id}).status_code == 400
    response = get(client, f"{BOARD}/lane-pools", insider_token, htmx=True, params={"experiment_id": experiment.id, "origin": "experiment"})
    assert response.status_code == 200, response.text

    form = {f"pool:{card.id}": "1", f"lane:{card.id}:3": "on", f"lane:{card.id}:4": "on"}
    response = post_form(client, f"{BOARD}/lane-pools/save", form, insider_token, params={"experiment_id": experiment.id, "origin": "experiment"}, htmx=True)
    assert_htmx_redirect(response, f"/experiments/{experiment.id}")
    # real lanes, through the experiment's lane actions
    assert sorted(link.lane_num for link in _reload(session, pool).lane_links) == [3, 4]


def test_experiment_past_draft_takes_no_more_notes(client: TestClient, session: SyncSession, insider_token: str, locked):
    plan, card, _, experiment = locked
    experiment = _reload(session, experiment)
    experiment.status = C.ExperimentStatus.LOADED
    session.save(experiment, flush=True)
    _commit(session)

    response = post_form(client, f"{BOARD}/add-entry", {"text": "too late"}, insider_token, params={"pool_design_id": card.id}, htmx=True)

    assert response.status_code == 400
    assert _reload(session, card).entries == []


# ── cycles from the libraries' read structures ───────────────────────────────

def _with_libraries(session: SyncSession, pool: models.Pool, *read_structures: str | None) -> None:
    """Libraries in the pool with these read structures (their own; None: no read structure)."""
    for read_structure in read_structures:
        library = create_library(session, pool.owner, pool.seq_request)
        library.pool_id = pool.id
        library.read_structure = read_structure
        session.save(library, flush=True)


def _board_card(session: SyncSession, pool: models.Pool) -> plan_board.Card:
    session.expire_all()
    board = plan_board.load(session)
    cards = board.cards + board.pool_cards + [c for ct in board.containers for c in ct.cards]
    return next(c for c in cards if c.design.pool_id == pool.id)


def test_pool_card_cycles_are_the_most_its_libraries_need(session: SyncSession, insider):
    pool = _pool(session, insider)
    _with_libraries(session, pool, "51T,8B,8B,51T", "6M4S91T,12B,12B,101S")
    # the protocol's read structure counts too
    protocol = create_protocol(session)
    protocol.read_structure = "28T,10B,10B,90T"
    library = create_library(session, insider, pool.seq_request)
    library.pool_id, library.protocol_id = pool.id, protocol.id
    _commit(session)

    card = _board_card(session, pool)

    assert card.cycles_from_pool
    assert card.cycles == "101-12-12-101"
    assert card.cycles_incomplete is None


def test_pool_cycles_win_over_the_cards_once_every_library_has_a_read_structure(session: SyncSession, insider):
    pool = _pool(session, insider)
    _with_libraries(session, pool, "51T,8B,8B,51T", None)
    design = _card(session, pool=pool)
    design.cycles_r1, design.cycles_i1, design.cycles_i2, design.cycles_r2 = 151, 8, 8, 151
    _commit(session)

    # one library has no read structure: the card's cycles stay
    card = _board_card(session, pool)
    assert not card.cycles_from_pool
    assert card.cycles == "151-8-8-151"

    library = session.scalars(sa.select(models.Library).where(models.Library.pool_id == pool.id, models.Library._read_structure.is_(None))).one()
    library.read_structure = "101T,8B,8B,101T"
    _commit(session)

    card = _board_card(session, pool)
    assert card.cycles_from_pool
    assert card.cycles == "101-8-8-101"


def test_partial_pool_cycles_are_shown_when_the_card_has_none(session: SyncSession, insider):
    pool = _pool(session, insider)
    _with_libraries(session, pool, "51T,8B,8B,51T", None, "R1:not a read structure")
    _commit(session)

    card = _board_card(session, pool)

    assert card.cycles_from_pool
    assert card.cycles == "51-8-8-51"
    assert card.cycles_incomplete == "2 of 3 libraries have no read structure: the pool may need more cycles"


def test_flow_cell_needs_and_create_form_use_the_pool_cycles(client: TestClient, session: SyncSession, insider, insider_token: str):
    plan = _plan(session, SEPARATE, name="Tuesday S4")
    pool = _pool(session, insider)
    _with_libraries(session, pool, "151T,10B,10B,151T")
    _card(session, plan, pool=pool)
    design = _card(session, plan, name="design pool")
    design.cycles_r1, design.cycles_i1, design.cycles_i2, design.cycles_r2 = 51, 8, 8, 201
    _commit(session)

    container = next(c for c in plan_board.load(session).containers if c.plan is not None and c.plan.id == plan.id)
    assert container.cycles == "151-10-10-201"
    assert container.cycle_target == [151, 10, 10, 201]

    response = get(client, CREATE_EXPERIMENT, insider_token, htmx=True)
    assert response.status_code == 200, response.text
    assert 'data-cycles="151,10,10,201"' in response.text

    response = get(client, f"{BOARD}/board", insider_token, htmx=True)
    assert response.status_code == 200, response.text
    assert "from their read structures" in response.text
