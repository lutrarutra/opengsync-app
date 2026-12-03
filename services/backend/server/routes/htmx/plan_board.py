"""Planning board on the Design page: plan which pools go on which flow cell.

Writes pool designs and flow cell designs. Every LIMS pool shows as a card; its pool design is written with
the first change made on it (a card names itself by pool_design_id, or by pool_id until it is saved).
Real records change only through the platform's own actions:
a LIMS pool dropped on a Draft experiment is linked as the experiment's "Select pools" would do it.
Each control changes one thing. Edits that cannot change a flow cell's totals (date, to-do, hold) answer
with the card alone; everything else answers with the board.
"""
import datetime as dt
from typing import Any, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query, Request

from opengsync_db import SyncSession, models, queries as Q, categories as C, actions

from ...core import dependencies, exceptions as exc, plan_board, plan_lanes, responses
from ... import forms
from ...forms.actions.StoreSamplesAction import store_items

router = APIRouter(prefix="/plan_board", tags=["plan_board"], dependencies=[Depends(dependencies.require_insider)])

EditorKind = Literal["date", "note", "todo", "entry-edit", "hold", "link", "details"]
ENTRY_LENGTH = 2000
NAME_LENGTH = models.PoolDesign.name.type.length
PLAN_NAME_LENGTH = models.FlowCellDesign.name.type.length


def _form(request: Request) -> dict[str, Any]:
    return getattr(request.state, "form_data", None) or {}


def _text(form: dict[str, Any], key: str, max_length: int) -> str | None:
    value = str(form.get(key) or "").strip()
    if len(value) > max_length:
        raise ValueError(f"At most {max_length} characters")
    return value or None


def _ok(message: str) -> responses.FlashMessage:
    return responses.flash(message, "success")


def _refuse(message: str):
    """An error for a form on the board, answered in place: nothing is swapped, so what was typed stays."""
    return responses.htmx_response(flash=responses.flash(message, "error"), re_swap="none")


def _board(session: SyncSession, flash: responses.FlashMessage | None = None):
    """The whole board, with a flash for what was just written. Cards released from experiments that left
    Draft while loading are reported too."""
    session.flush()
    session.expire_all()
    board = plan_board.load(session)
    if board.released:
        note = "; ".join(board.released)
        flash = responses.flash(f"{flash.message}. {note}" if flash else note, "warning")
    return responses.htmx_response(
        template="components/design/plan_board.html", board=board, workflow_groups=plan_board.WORKFLOW_GROUPS, flash=flash,
    )


def _card(session: SyncSession, pool_design_id: int, message: str):
    """One card, after an edit that cannot change a flow cell's totals. It replaces the card element the request
    came from, also when that was a LIMS pool's card that has just been saved."""
    session.flush()
    session.expire_all()
    card = plan_board.load_card(session, pool_design_id)
    return responses.htmx_response(
        template="components/design/plan_card.html", card=card, cycle_target=plan_board.card_cycle_target(card.design),
        flash=_ok(message),
    )


def _editor(session: SyncSession, design: models.PoolDesign, kind: str, error: str | None = None, **context):
    if kind == "link":
        context["link_form"] = forms.models.PlanCardLinkForm(design)
    if kind == "details":
        context["library_types"] = list(C.LibraryType)
    # a failed save comes back into the editor, whatever the form targeted
    key = plan_board.design_key(design)
    return responses.htmx_response(
        template="components/design/plan_card_editor.html",
        re_target=f"#plan-card-{key}-editor" if error else None,
        re_swap="innerHTML" if error else None,
        flash=responses.flash(error, "error") if error else None,
        design=design, card_key=key, card_ref=plan_board.design_ref(design),
        kind=kind, error=error, values=context.pop("values", None), **context,
    )


def _check_experiment_open(experiment: models.Experiment | None) -> None:
    """Experiments past Draft are not edited from the board."""
    if experiment is not None and experiment.status != plan_board.OPEN_EXPERIMENT_STATUS:
        raise exc.BadRequestException(f"Experiment {experiment.name} is {experiment.status.label}: it is no longer planned here")


def _design(session: SyncSession, pool_design_id: int) -> models.PoolDesign:
    """A card that can still be edited: not on a plan whose experiment is past Draft."""
    design = session.get_one(Q.pool_design.select(id=pool_design_id))
    if design.flow_cell_design is not None:
        _check_experiment_open(design.flow_cell_design.experiment)
    return design


def _card_design(session: SyncSession, pool_design_id: int | None, pool_id: int | None) -> models.PoolDesign:
    """The card a request names: a pool design, or a LIMS pool's card. A pool without a pool design gets one that
    is not saved yet; _save writes it with the first change."""
    if pool_design_id is not None:
        return _design(session, pool_design_id)
    if pool_id is None:
        raise exc.BadRequestException("Missing card")
    existing = session.scalars(sa.select(models.PoolDesign.id).where(models.PoolDesign.pool_id == pool_id)).first()
    if existing is not None:
        return _design(session, existing)
    pool = session.get_one(Q.pool.select(id=pool_id))
    if pool.experiment is not None:
        _check_experiment_open(pool.experiment)
    elif pool.status not in plan_board.PLACEABLE_POOL_STATUSES:
        raise exc.BadRequestException(f"Pool {pool.name} is {pool.status.label}: it is no longer planned here")
    return plan_board.pool_card_design(pool)


def _save(session: SyncSession, design: models.PoolDesign) -> models.PoolDesign:
    """Write the card. A LIMS pool's card saved for the first time joins the flow cell of the experiment its pool
    is on, so it stays where it is shown."""
    if design.id is None and design.pool is not None and design.pool.experiment is not None:
        design.flow_cell_design_id = _plan_for_experiment(session, design.pool.experiment).id
    session.save(design, flush=True)
    return design


def _entry(session: SyncSession, entry_id: int) -> tuple[models.TODOComment, models.PoolDesign | None, models.FlowCellDesign | None]:
    """A note or to-do, with what it is on: a card, or a flow cell (either must still be editable)."""
    entry = session.get(models.TODOComment, entry_id)
    if entry is not None and entry.pool_design_id is not None:
        return entry, _design(session, entry.pool_design_id), None
    if entry is not None and entry.flow_cell_design_id is not None:
        return entry, None, _plan(session, entry.flow_cell_design_id)
    raise exc.NotFoundException("No such note or to-do")


def _entry_editor(kind: str, design: models.PoolDesign | None = None, plan: models.FlowCellDesign | None = None,
                  entry: models.TODOComment | None = None):
    """The editor of a note or to-do: a new one ("note" or "todo", which only sets the checkbox) on a card or a
    flow cell, or an existing one ("entry-edit")."""
    return responses.htmx_response(
        template="components/design/plan_entry_editor.html", kind=kind, entry=entry, plan=plan,
        card_key=plan_board.design_key(design) if design is not None else None,
        card_ref=plan_board.design_ref(design) if design is not None else None,
    )


def _entry_answer(session: SyncSession, design: models.PoolDesign | None, message: str):
    """A card's entries changed: the card alone; a flow cell's: the board."""
    if design is not None:
        return _card(session, design.id, message)
    return _board(session, flash=_ok(message))


def _entry_values(request: Request) -> tuple[str, bool]:
    """Text and whether it can be ticked off (a to-do) from an entry editor."""
    form = _form(request)
    text = _text(form, "text", ENTRY_LENGTH)
    if text is None:
        raise ValueError("Write something")
    return text, str(form.get("checkable") or "") not in ("", "false", "0")


def _plan(session: SyncSession, flow_cell_design_id: int) -> models.FlowCellDesign:
    """A plan that can still be edited: its experiment, if any, is Draft."""
    plan = session.get_one(Q.flow_cell_design.select(id=flow_cell_design_id))
    _check_experiment_open(plan.experiment)
    return plan


def _open_plan(session: SyncSession, flow_cell_design_id: int) -> models.FlowCellDesign:
    """A plan that takes pools: editable and not archived."""
    plan = _plan(session, flow_cell_design_id)
    if plan.task_status >= C.TaskStatus.COMPLETED:
        raise exc.BadRequestException(f"Flow cell design {plan.name} is archived")
    return plan


def _new_plan_name(session: SyncSession) -> str:
    return f"Flow cell {session.count(Q.flow_cell_design.select()) + 1}"[:PLAN_NAME_LENGTH]


def _plan_for_experiment(session: SyncSession, experiment: models.Experiment) -> models.FlowCellDesign:
    """The plan attached to a Draft experiment, made on first use."""
    _check_experiment_open(experiment)
    plan = session.scalars(sa.select(models.FlowCellDesign).where(models.FlowCellDesign.experiment_id == experiment.id)).first()
    if plan is None:
        plan = Q.flow_cell_design.create(name=experiment.name[:PLAN_NAME_LENGTH], flow_cell_type=experiment.workflow.flow_cell_type)
        plan.experiment_id = experiment.id
        plan.shared_lanes = experiment.workflow.combined_lanes
        session.save(plan, flush=True)
    return plan


def _link_to_experiment(session: SyncSession, design: models.PoolDesign, experiment: models.Experiment | None) -> tuple[bool, str | None]:
    """Link the card's LIMS pool (any status) to the experiment, as "Select pools" on the experiment does. A design
    pool is not a pool: it stays planned on the flow cell. Returns whether it was linked, and what to tell the user."""
    pool = design.pool
    if experiment is None or pool is None or pool.experiment_id is not None:
        return False, None
    lanes = plan_board.add_to_experiment(session, design, experiment)
    on = "" if experiment.workflow.combined_lanes else (f" on lane{'s' if len(lanes or []) > 1 else ''} {', '.join(map(str, lanes))}" if lanes else ", on no lane yet")
    return True, f"Pool {pool.name} added to experiment {experiment.name}{on}"


def _apply_order(session: SyncSession, order: str | None, plan_id: int | None, new_design: models.PoolDesign | None = None) -> None:
    """Number the cards of one list in the order the board sent: "design:12,pool:5,..." (a pool token is the
    card just made from that pool). The list is Design pools (plan_id None) or one flow cell's."""
    if not order:
        return
    position = 0
    for token in order.split(","):
        kind, _, value = token.partition(":")
        if not value.isdigit():
            continue
        if kind == "pool" and new_design is not None and new_design.pool_id == int(value):
            design = new_design
        elif kind == "design":
            design = session.get(models.PoolDesign, int(value))
        else:
            continue
        if design is None or design.flow_cell_design_id != plan_id:
            continue  # not in this list (any more): leave it
        design.position = position
        position += 1


@router.get("/board")
def render_plan_board(session: SyncSession = Depends(dependencies.db_session)):
    """Pools to place on the left, flow cells (plans and Draft experiments) on the right."""
    return _board(session)


@router.get("/experiment-preview")
def preview_experiment_from_plan(
    session: SyncSession = Depends(dependencies.db_session),
    flow_cell_design_id: str | None = Query(None),
    workflow: str | None = Query(None),
):
    """In the Create Experiment form: what creating the experiment from the picked plan does with its pools, and
    on which lanes they go, for the workflow chosen in the form. Writes nothing."""
    if not flow_cell_design_id or not flow_cell_design_id.isdigit():
        return responses.htmx_response(content="")
    plan = session.get_one(Q.flow_cell_design.select(id=int(flow_cell_design_id)))
    chosen = C.ExperimentWorkFlow.get(int(workflow)) if workflow and workflow.isdigit() else None
    return responses.htmx_response(
        template="components/design/experiment_plan_preview.html", preview=plan_board.experiment_preview(plan, chosen),
    )


@router.get("/editor")
def render_plan_card_editor(
    session: SyncSession = Depends(dependencies.db_session),
    pool_design_id: int | None = Query(None),
    pool_id: int | None = Query(None),
    flow_cell_design_id: int | None = Query(None),
    kind: EditorKind = Query(...),
    entry_id: int | None = Query(None),
):
    """A small inline editor for one property of a card. Notes and to-dos: "note" / "todo" add one to the card
    or, with flow_cell_design_id, to the flow cell; "entry-edit" changes entry_id. Opening it writes nothing."""
    if kind == "entry-edit":
        if entry_id is None:
            raise exc.BadRequestException("Missing note or to-do")
        entry, design, plan = _entry(session, entry_id)
        return _entry_editor(kind, design=design, plan=plan, entry=entry)
    if kind in ("note", "todo"):
        if flow_cell_design_id is not None:
            return _entry_editor(kind, plan=_plan(session, flow_cell_design_id))
        return _entry_editor(kind, design=_card_design(session, pool_design_id, pool_id))
    return _editor(session, _card_design(session, pool_design_id, pool_id), kind)


@router.post("/drop")
def drop_on_plan_board(
    session: SyncSession = Depends(dependencies.db_session),
    item: Literal["design", "pool"] = Query(...),
    item_id: int = Query(...),
    target: Literal["pools", "plan", "experiment", "new"] = Query(...),
    target_id: int | None = Query(None),
    order: str | None = Query(None, max_length=10000),
):
    """A card or LIMS pool dropped somewhere. A LIMS pool gets a pool design (a card) first, unless it is
    dropped back on the pool columns, which changes nothing."""
    if item == "pool" and target == "pools":
        return _board(session)
    if item == "pool":
        design = _card_design(session, None, item_id)
    else:
        design = _design(session, item_id)

    if (reason := plan_board.locked_reason(design)) is not None:
        raise exc.BadRequestException(reason)

    experiment: models.Experiment | None = None
    if target == "pools":
        design.flow_cell_design_id = None
        design.lanes = None
        done = f"{design.name} taken off its flow cell"
    elif target == "new":
        plan = Q.flow_cell_design.create(name=_new_plan_name(session))
        session.save(plan, flush=True)
        design.flow_cell_design_id = plan.id
        design.lanes = None
        done = f"New flow cell {plan.name} with {design.name}"
    else:
        if target_id is None:
            raise exc.BadRequestException("Missing target")
        if target == "plan":
            plan = _open_plan(session, target_id)
        else:
            plan = _plan_for_experiment(session, session.get_one(Q.experiment.select(id=target_id)))
        if design.flow_cell_design_id != plan.id:
            design.lanes = None
        design.flow_cell_design_id = plan.id
        experiment = plan.experiment
        done = f"{design.name} planned on {plan.experiment.name if plan.experiment else plan.name}"

    _save(session, design)
    if target in ("pools", "plan", "experiment"):
        _apply_order(session, order, design.flow_cell_design_id, new_design=design)
    linked, note = _link_to_experiment(session, design, experiment)
    if linked:
        return _board(session, flash=_ok(note or done))
    return _board(session, flash=responses.flash(f"{done}. {note}", "info") if note else _ok(done))


@router.post("/reorder")
def reorder_plan_cards(
    session: SyncSession = Depends(dependencies.db_session),
    target: Literal["pools", "plan"] = Query(...),
    target_id: int | None = Query(None),
    order: str = Query(..., max_length=10000),
):
    """Cards moved within one list (Design pools, or a flow cell): keep that order."""
    plan_id = None
    if target == "plan":
        if target_id is None:
            raise exc.BadRequestException("Missing target")
        plan_id = _plan(session, target_id).id
    _apply_order(session, order, plan_id)
    return _board(session, flash=_ok("Order saved"))


def _link_refusal(session: SyncSession, design: models.PoolDesign, pool: models.Pool, relink: bool = False) -> str | None:
    """Why the card cannot be linked to the pool, if it cannot. relink: the card may already stand for another
    pool (the link editor), not only a design pool dropped on a LIMS pool."""
    if design.pool_id == pool.id:
        return f"Card {design.name} already stands for pool {pool.name}"
    if design.pool_id is not None and not relink:
        return f"Card {design.name} already stands for a LIMS pool"
    if pool.experiment_id is not None or pool.status not in plan_board.PLACEABLE_POOL_STATUSES:
        return f"Pool {pool.name} cannot be planned any more ({pool.status.label})"
    other = session.scalars(sa.select(models.PoolDesign).where(
        models.PoolDesign.pool_id == pool.id, models.PoolDesign.id.is_distinct_from(design.id),
    )).first()
    if other is not None:
        return f"Card {other.name} already stands for pool {pool.name}: it has its own notes"
    return None


@router.get("/link-preview")
def preview_plan_card_link(
    session: SyncSession = Depends(dependencies.db_session),
    pool_design_id: int = Query(...),
    pool_id: int = Query(...),
    relink: bool = Query(False),
):
    """What linking the card to the pool will do, and where they disagree; shown before the link is made.
    Writes nothing."""
    design = _design(session, pool_design_id)
    pool = session.get_one(Q.pool.select(id=pool_id))
    refusal = _link_refusal(session, design, pool, relink=relink)
    plan = design.flow_cell_design
    experiment = plan.experiment if plan is not None else None
    card_reads = plan_board.reads(design.num_m_requested_reads)
    pool_reads = plan_board.reads(pool.num_m_reads_requested)
    warnings: list[str] = []
    if design.name != pool.name:
        warnings.append(f"Names differ: the card is called {design.name}, it will take the pool's name {pool.name}")
    if card_reads is not None and pool_reads is not None and abs(card_reads - pool_reads) > 1e-6:
        warnings.append(f"Reads differ: {card_reads:g} M planned on the card, {pool_reads:g} M requested for the pool; the pool's count is used from now on")
    if design.library_type is not None and pool.libraries and design.library_type not in {lib.type for lib in pool.libraries}:
        warnings.append(f"Library type differs: the card expects {design.library_type.abbreviation}, the pool has none of that type")
    return responses.htmx_response(
        template="components/design/plan_link_preview.html",
        design=design, pool=pool, refusal=refusal, warnings=warnings, plan=plan, experiment=experiment,
        card_reads=card_reads, pool_reads=pool_reads,
    )


@router.post("/link-pool")
def link_plan_card_to_pool(
    session: SyncSession = Depends(dependencies.db_session),
    pool_design_id: int = Query(...),
    pool_id: int = Query(...),
):
    """A design pool dropped on a LIMS pool: the card now stands for that pool (as the link icon does).
    Notes, to-do and flow cell stay. On a Draft experiment's flow cell the pool is added to it."""
    design = _design(session, pool_design_id)
    pool = session.get_one(Q.pool.select(id=pool_id))
    if (refusal := _link_refusal(session, design, pool)) is not None:
        raise exc.BadRequestException(refusal)
    message = f"{design.name} is now pool {pool.name}"
    design.pool_id = pool.id
    design.name = pool.name[:NAME_LENGTH]  # the card now stands for the LIMS pool, and takes its name
    session.save(design, flush=True)
    session.refresh(design)
    plan = design.flow_cell_design
    linked, note = _link_to_experiment(session, design, plan.experiment if plan is not None else None)
    if note:
        message = f"{message}. {note}"
    return _board(session, flash=responses.flash(message, "success"))


@router.post("/store-pool")
def store_plan_card_pool(session: SyncSession = Depends(dependencies.db_session), pool_id: int = Query(...)):
    """An Accepted pool has arrived: mark it Stored as Store Samples on its request does (its request moves on
    once all its pools are stored)."""
    pool = session.get_one(Q.pool.select(id=pool_id))
    if pool.status != C.PoolStatus.ACCEPTED:
        raise exc.BadRequestException(f"Pool {pool.name} is {pool.status.label}: only Accepted pools can be marked stored")
    if pool.experiment is not None:
        _check_experiment_open(pool.experiment)
    request = pool.seq_request
    request_status = request.status if request is not None else None
    store_items(session, pools=[pool], subject=request)
    message = f"Pool {pool.name} stored"
    if request is not None and request.status != request_status:
        message += f"; request {request.identifier} is now {request.status.label}"
    return _board(session, flash=_ok(message))


@router.post("/quick-add")
def quick_add_plan_card(request: Request, session: SyncSession = Depends(dependencies.db_session)):
    """Add a design pool from a name (and its reads and cycles, if known); everything else is filled in on the card."""
    form = _form(request)
    try:
        name = _text(form, "name", NAME_LENGTH)
        if name is None:
            raise ValueError("Give it a name")
        cycles = plan_board.parse_cycles(str(form.get("cycles") or ""), required=False)
        text = str(form.get("num_m_requested_reads") or "").strip().replace(",", ".")
        try:
            num_m_reads = float(text) if text else None
        except ValueError:
            raise ValueError("Reads: a number of million reads, e.g. 400")
        if num_m_reads is not None and not (0 <= num_m_reads < float("inf")):
            raise ValueError("Reads cannot be negative")
    except ValueError as e:
        return _refuse(str(e))
    r1, i1, i2, r2 = cycles if cycles is not None else (None, None, None, None)
    design = models.PoolDesign(name=name, cycles_r1=r1, cycles_i1=i1, cycles_i2=i2, cycles_r2=r2, num_m_requested_reads=num_m_reads)
    session.save(design, flush=True)
    return _board(session, flash=_ok(f"Design pool {name} added"))


@router.post("/set-date")
def set_plan_card_date(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int | None = Query(None), pool_id: int | None = Query(None)):
    design = _card_design(session, pool_design_id, pool_id)
    value = str(_form(request).get("expected_date") or "").strip()
    try:
        design.expected_date = dt.date.fromisoformat(value) if value else None
    except ValueError:
        return _editor(session, design, "date", error="Not a date")
    _save(session, design)
    return _card(session, design.id, f"Expected arrival of {design.name} {'set to ' + str(design.expected_date) if design.expected_date else 'cleared'}")


@router.post("/add-entry")
def add_plan_card_entry(
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    user: models.User = Depends(dependencies.require_insider),
    pool_design_id: int | None = Query(None), pool_id: int | None = Query(None),
):
    """Add a note, or a to-do (checkable), to the card; earlier ones stay."""
    design = _card_design(session, pool_design_id, pool_id)
    try:
        text, checkable = _entry_values(request)
    except ValueError as e:
        return _refuse(str(e))
    _save(session, design)
    session.add(models.TODOComment(
        text=text, author_id=user.id, pool_design_id=design.id, task_status=C.TaskStatus.DRAFT if checkable else None,
    ))
    return _card(session, design.id, f"{'To-do' if checkable else 'Note'} added to {design.name}")


@router.post("/plan/add-entry")
def add_plan_entry(
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    user: models.User = Depends(dependencies.require_insider),
    flow_cell_design_id: int = Query(...),
):
    """Add a note, or a to-do (checkable), to the flow cell."""
    plan = _plan(session, flow_cell_design_id)
    try:
        text, checkable = _entry_values(request)
    except ValueError as e:
        return _refuse(str(e))
    session.add(models.TODOComment(
        text=text, author_id=user.id, flow_cell_design_id=plan.id, task_status=C.TaskStatus.DRAFT if checkable else None,
    ))
    return _board(session, flash=_ok(f"{'To-do' if checkable else 'Note'} added to {plan.name}"))


@router.post("/set-entry")
def set_plan_entry(request: Request, session: SyncSession = Depends(dependencies.db_session), entry_id: int = Query(...)):
    """Change a note or to-do: its text, and whether it can be ticked off. Empty text removes it."""
    entry, design, plan = _entry(session, entry_id)
    owner = design.name if design is not None else plan.name if plan is not None else ""
    form = _form(request)
    if not str(form.get("text") or "").strip():
        session.delete(entry)
        return _entry_answer(session, design, f"Removed from {owner}")
    try:
        text, checkable = _entry_values(request)
    except ValueError as e:
        return _refuse(str(e))
    entry.text = text
    if not checkable:
        entry.task_status = None
    elif entry.task_status is None:
        entry.task_status = C.TaskStatus.DRAFT
    return _entry_answer(session, design, f"Saved on {owner}")


@router.post("/toggle-entry")
def toggle_plan_entry(session: SyncSession = Depends(dependencies.db_session), entry_id: int = Query(...)):
    """Tick a to-do off, or untick it. It stays either way (crossed out when done)."""
    entry, design, plan = _entry(session, entry_id)
    if entry.task_status is None:
        raise exc.BadRequestException("A note cannot be ticked off")
    done = entry.task_status != C.TaskStatus.COMPLETED
    entry.task_status = C.TaskStatus.COMPLETED if done else C.TaskStatus.DRAFT
    owner = design.name if design is not None else plan.name if plan is not None else ""
    return _entry_answer(session, design, f"To-do on {owner} {'done' if done else 'open again'}")


@router.post("/set-hold")
def set_plan_card_hold(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int | None = Query(None), pool_id: int | None = Query(None)):
    """Put on hold with a reason; empty resumes."""
    design = _card_design(session, pool_design_id, pool_id)
    try:
        design.hold_reason = _text(_form(request), "hold_reason", 256)
    except ValueError as e:
        return _editor(session, design, "hold", error=str(e))
    _save(session, design)
    return _card(session, design.id, f"{design.name} {'put on hold' if design.hold_reason else 'resumed'}")


@router.post("/toggle-lane")
def toggle_plan_card_lane(
    session: SyncSession = Depends(dependencies.db_session),
    pool_design_id: int = Query(...),
    lane: int = Query(..., ge=1),
):
    """Plan the pool on a lane, or take it off (flow cells with separate lanes)."""
    design = _design(session, pool_design_id)
    plan = design.flow_cell_design
    if plan is None or plan.shared_lanes:
        raise exc.BadRequestException("Lanes are picked per pool only on flow cells with separate lanes")
    fct = plan.experiment.workflow.flow_cell_type if plan.experiment is not None else plan.stored_flow_cell_type
    if fct is None or lane > fct.num_lanes:
        raise exc.BadRequestException("No such lane on this flow cell")
    lanes = set(design.lanes or [])
    lanes.symmetric_difference_update({lane})
    design.lanes = sorted(lanes) or None
    return _board(session, flash=_ok(f"{design.name} {'planned on' if lane in lanes else 'taken off'} lane {lane}"))


@router.post("/toggle-experiment-lane")
def toggle_experiment_pool_lane(
    session: SyncSession = Depends(dependencies.db_session),
    pool_id: int = Query(...),
    lane: int = Query(..., ge=1),
):
    """Put a pool that is on a Draft experiment with separate lanes on a lane, or take it off: the real lane, as
    the lane buttons on the experiment page do."""
    pool = session.get_one(Q.pool.select(id=pool_id))
    experiment = pool.experiment
    if experiment is None:
        raise exc.BadRequestException(f"Pool {pool.name} is on no experiment")
    _check_experiment_open(experiment)
    if experiment.workflow.combined_lanes:
        raise exc.BadRequestException(f"{experiment.name} shares its lanes: every pool is on every lane")
    lane_row = session.scalars(sa.select(models.Lane).where(models.Lane.experiment_id == experiment.id, models.Lane.number == lane)).first()
    if lane_row is None:
        raise exc.BadRequestException(f"{experiment.name} has no lane {lane}")
    if any(link.lane_num == lane for link in pool.lane_links):
        actions.remove_pool_from_lane(session, experiment=experiment, pool=pool, lane=lane_row)
        message = f"Pool {pool.name} taken off lane {lane} of {experiment.name}"
    else:
        actions.add_pool_to_lane(session, experiment=experiment, pool=pool, lane=lane_row)
        message = f"Pool {pool.name} put on lane {lane} of {experiment.name}"
    return _board(session, flash=_ok(message))


@router.post("/set-links")
def set_plan_card_links(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int | None = Query(None), pool_id: int | None = Query(None)):
    """Point the card at a LIMS pool (or at none). A pool on a Draft experiment's flow cell joins the experiment (as
    linking by dragging does); nothing else about it changes."""
    design = _card_design(session, pool_design_id, pool_id)
    form = _form(request)
    ids: dict[str, int | None] = {}
    for key in ("pool_id",):
        value = str(form.get(key) or "").strip()
        if value and not value.isdigit():
            return _editor(session, design, "link", error="Pick from the list")
        ids[key] = int(value) if value else None
    if ids["pool_id"] is not None and ids["pool_id"] != design.pool_id:
        session.get_one(Q.pool.select(id=ids["pool_id"]))
        other = session.scalars(sa.select(models.PoolDesign).where(
            models.PoolDesign.pool_id == ids["pool_id"], models.PoolDesign.id.is_distinct_from(design.id),
        )).first()
        if other is not None:
            return _editor(session, design, "link", error=f"Card {other.name} already stands for this pool")
    if ids["pool_id"] is not None and ids["pool_id"] != design.pool_id:
        design.name = session.get_one(Q.pool.select(id=ids["pool_id"])).name[:NAME_LENGTH]
    design.pool_id = ids["pool_id"]
    _save(session, design)
    # on a Draft experiment's flow cell the newly linked pool joins the experiment, as linking by dragging does
    session.flush()
    session.refresh(design)
    plan = design.flow_cell_design
    _, note = _link_to_experiment(session, design, plan.experiment if plan is not None else None)
    message = f"Links of {design.name} saved"
    return _board(session, flash=_ok(f"{message}. {note}" if note else message))


@router.post("/set-details")
def set_plan_card_details(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int | None = Query(None), pool_id: int | None = Query(None)):
    """What the card is: name, library type, size, reads and cycles."""
    design = _card_design(session, pool_design_id, pool_id)
    form = _form(request)
    try:
        name = _text(form, "name", NAME_LENGTH)
        if name is None:
            raise ValueError("Give it a name")
        lt = str(form.get("library_type") or "").strip()
        library_type = C.LibraryType.get(int(lt)) if lt else None
        n = str(form.get("num_samples") or "").strip()
        num_samples = int(n) if n else None
        reads = str(form.get("num_m_requested_reads") or "").strip().replace(",", ".")
        num_m_reads = float(reads) if reads else None
        if (num_samples is not None and num_samples < 0) or (num_m_reads is not None and num_m_reads < 0):
            raise ValueError("Numbers cannot be negative")
        cycles = plan_board.parse_cycles(str(form.get("cycles") or ""), required=False)
    except (ValueError, KeyError) as e:
        message = str(e) if isinstance(e, ValueError) and "invalid literal" not in str(e) and "could not convert" not in str(e) else "Check the numbers"
        return _editor(session, design, "details", error=message, values=form)

    design.name, design.library_type = name, library_type
    design.num_samples, design.num_m_requested_reads = num_samples, num_m_reads
    design.cycles_r1, design.cycles_i1, design.cycles_i2, design.cycles_r2 = cycles if cycles is not None else (None, None, None, None)
    _save(session, design)
    return _board(session, flash=_ok(f"{design.name} saved"))


@router.delete("/delete")
def delete_plan_card(session: SyncSession = Depends(dependencies.db_session), pool_design_id: int = Query(...)):
    """Delete a card (the pool design). Linked requests and pools are not touched; a LIMS pool's card goes back
    to an empty one."""
    design = _design(session, pool_design_id)
    name = design.name
    session.delete(design)
    return _board(session, flash=_ok(f"Notes on {name} cleared" if design.pool_id else f"{name} removed from the board"))


@router.post("/plan/rename")
def rename_plan(request: Request, session: SyncSession = Depends(dependencies.db_session), flow_cell_design_id: int = Query(...)):
    plan = _open_plan(session, flow_cell_design_id)
    try:
        name = _text(_form(request), "name", PLAN_NAME_LENGTH)
    except ValueError as e:
        return _refuse(str(e))
    if name is None:
        return _refuse("A flow cell needs a name")
    plan.name = name
    return _board(session, flash=_ok(f"Flow cell renamed to {name}"))


@router.post("/plan/workflow")
def set_plan_workflow(request: Request, session: SyncSession = Depends(dependencies.db_session), flow_cell_design_id: int = Query(...)):
    """The plan's workflow: it sets the flow cell type and how pools are put on lanes (Standard: every pool on every
    lane; XP: separate lanes, each pool on the lanes picked for it), as the experiment's workflow will."""
    plan = _open_plan(session, flow_cell_design_id)
    if plan.experiment is not None:
        raise exc.BadRequestException("The experiment's workflow is changed on the experiment page")
    value = str(_form(request).get("workflow") or "").strip()
    workflow = C.ExperimentWorkFlow.get(int(value)) if value.isdigit() else None
    if workflow is None:
        plan.stored_flow_cell_type = None
        return _board(session, flash=_ok(f"{plan.name}: no workflow"))
    plan.stored_flow_cell_type = workflow.flow_cell_type
    plan.shared_lanes = workflow.combined_lanes
    n = workflow.flow_cell_type.num_lanes
    for design in plan.pool_designs:
        if design.lanes:
            design.lanes = [lane for lane in design.lanes if lane <= n] or None
    lanes = "shared lanes" if workflow.combined_lanes else "separate lanes"
    return _board(session, flash=_ok(f"{plan.name}: {workflow.label} ({lanes})"))


def _lane_container(session: SyncSession, flow_cell_design_id: int | None, experiment_id: int | None) -> plan_board.Container:
    """The flow cell (a plan, or a Draft experiment) whose pools are put on lanes; separate lanes only."""
    if flow_cell_design_id is not None:
        _plan(session, flow_cell_design_id)  # archived plans are not on the board: refused below
    elif experiment_id is not None:
        _check_experiment_open(session.get_one(Q.experiment.select(id=experiment_id)))
    else:
        raise exc.BadRequestException("Missing flow cell")
    board = plan_board.load(session)
    container = next((
        c for c in board.containers
        if (flow_cell_design_id is not None and c.plan is not None and c.plan.id == flow_cell_design_id)
        or (flow_cell_design_id is None and c.experiment is not None and c.experiment.id == experiment_id)
    ), None)
    if container is None:
        raise exc.BadRequestException("This flow cell is not on the board")
    if container.shared_lanes or container.flow_cell_type is None:
        raise exc.BadRequestException(f"{container.name}: pools are put on lanes one by one only with separate lanes")
    return container


def _posted_lanes(form: dict[str, Any]) -> dict[str, list[int]]:
    """Lanes by card key from the lane pools form: a "pool:<key>" field per pool and a "lane:<key>:<n>" box per
    ticked lane."""
    lanes: dict[str, list[int]] = {}
    for name in form:
        if name.startswith("pool:"):
            lanes.setdefault(name[5:], [])
    for name in form:
        if name.startswith("lane:"):
            key, _, number = name[5:].rpartition(":")
            if key in lanes and number.isdigit():
                lanes[key].append(int(number))
    return lanes


LaneOrigin = Literal["board", "experiment"]
"""Where Lane pools was opened: the planning board, or the experiment's checklist (saving goes back there)."""


def _lane_pools(
    session: SyncSession, container: plan_board.Container, lanes: dict[str, list[int]], changed: bool,
    note: str | None = None, active_lane: int | None = None, origin: LaneOrigin = "board",
):
    return responses.htmx_response(
        template="components/design/lane_pools.html",
        assignment=plan_lanes.check(session, container, lanes), changed=changed, note=note, active_lane=active_lane,
        ref=({"flow_cell_design_id": container.plan.id} if container.plan is not None and origin == "board"
             else {"experiment_id": container.experiment.id if container.experiment else None})
            | ({"origin": origin} if origin != "board" else {}),
    )


@router.get("/lane-pools")
def lane_pools(
    session: SyncSession = Depends(dependencies.db_session),
    flow_cell_design_id: int | None = Query(None),
    experiment_id: int | None = Query(None),
    origin: LaneOrigin = Query("board"),
):
    """Lane pools: put the flow cell's pools on lanes by hand or with an auto-assignment, each lane checked for
    barcode clashes. Nothing is written until saved."""
    container = _lane_container(session, flow_cell_design_id, experiment_id)
    return _lane_pools(session, container, plan_lanes.current_lanes(container), changed=False, origin=origin)


@router.post("/lane-pools/check")
def check_lane_pools(
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    flow_cell_design_id: int | None = Query(None),
    experiment_id: int | None = Query(None),
    auto: plan_board.SpreadMode | None = Query(None),
    origin: LaneOrigin = Query("board"),
):
    """The lanes as changed in the form (or by an auto-assignment), checked again. Writes nothing."""
    container = _lane_container(session, flow_cell_design_id, experiment_id)
    form = _form(request)
    lanes = _posted_lanes(form)
    active = str(form.get("active_lane") or "")
    note = None
    if auto is not None:
        lanes = plan_lanes.auto_lanes(container, lanes, auto)
        without = [c.design.name for c in container.cards + container.experiment_cards if not c.num_m_reads]
        note = ("Lanes filled up in order" if auto == "fill" else "Reads evened out over the lanes") + ", as few pools split as possible"
        if without:
            note += f". Reads not known, left as they were: {', '.join(without)}"
    return _lane_pools(
        session, container, lanes, changed=lanes != plan_lanes.current_lanes(container), note=note,
        active_lane=int(active) if active.isdigit() else None, origin=origin,
    )


@router.post("/lane-pools/save")
def save_lane_pools(
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    flow_cell_design_id: int | None = Query(None),
    experiment_id: int | None = Query(None),
    origin: LaneOrigin = Query("board"),
):
    """Save the lanes: real lanes for pools on the Draft experiment, planned lanes for the rest."""
    container = _lane_container(session, flow_cell_design_id, experiment_id)
    lanes = _posted_lanes(_form(request))
    assignment = plan_lanes.check(session, container, lanes)
    result = plan_lanes.save(session, container, lanes)
    message = f"{container.name}: lanes of {result.num_changed} pool{'s' if result.num_changed != 1 else ''} saved"
    problems = []
    if assignment.num_error_lanes:
        problems.append(f"barcode clashes on lane{'s' if assignment.num_error_lanes > 1 else ''} {', '.join(str(lane.number) for lane in assignment.lanes if lane.num_errors)}")
    if assignment.num_without_lanes:
        problems.append(f"{assignment.num_without_lanes} pool{'s' if assignment.num_without_lanes > 1 else ''} without a lane")
    if problems:
        message += ". Still: " + "; ".join(problems)
    flash = responses.flash(message, "warning" if problems else "success")
    if origin == "experiment" and container.experiment is not None:
        session.flush()
        return responses.htmx_response(redirect=responses.url_for("experiment_page", experiment_id=container.experiment.id), flash=flash)
    return _board(session, flash=flash)


@router.delete("/plan")
def delete_plan(session: SyncSession = Depends(dependencies.db_session), flow_cell_design_id: int = Query(...)):
    """Delete the plan; its cards go back to the pools to place. An experiment it became is not touched."""
    plan = _plan(session, flow_cell_design_id)
    for design in plan.pool_designs:
        design.flow_cell_design_id = None
        design.lanes = None
    session.delete(plan)
    return _board(session, flash=_ok(f"Flow cell {plan.name} removed; its pools are back in their columns"))


