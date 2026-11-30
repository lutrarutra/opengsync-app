"""Planning board on the Design page. Reads requests and pools; only ever writes pool designs.

Each control on a card changes one thing. Edits that cannot move a card (date, to-do, hold, flow cell)
answer with the card alone; edits that can (stage, links, details, adding, removing) with the board.
"""
import datetime as dt
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request

from opengsync_db import SyncSession, models, queries as Q, categories as C

from ...core import dependencies, exceptions as exc, plan_board, responses
from ... import forms

router = APIRouter(prefix="/plan_board", tags=["plan_board"], dependencies=[Depends(dependencies.require_insider)])

EditorKind = Literal["date", "todo", "hold", "link", "flowcell", "details"]
ARRIVES_AS = [C.SubmissionType.RAW_SAMPLES, C.SubmissionType.POOLED_LIBRARIES]
NAME_LENGTH = models.PoolDesign.name.type.length


def _form(request: Request) -> dict[str, Any]:
    return getattr(request.state, "form_data", None) or {}


def _text(form: dict[str, Any], key: str, max_length: int) -> str | None:
    value = str(form.get(key) or "").strip()
    if len(value) > max_length:
        raise ValueError(f"At most {max_length} characters")
    return value or None


def _show_done(form: dict[str, Any], show_done: bool) -> bool:
    return show_done or str(form.get("show_done", "")).lower() == "true"


def _board(session: SyncSession, show_done: bool, flash: responses.FlashMessage | None = None):
    return responses.htmx_response(
        template="components/design/plan_board.html",
        board=plan_board.load(session, show_done=show_done),
        flash=flash,
    )


def _card(session: SyncSession, pool_design_id: int):
    session.flush()
    session.expire_all()
    return responses.htmx_response(
        template="components/design/plan_card.html", card=plan_board.load_card(session, pool_design_id),
    )


def _editor(session: SyncSession, design: models.PoolDesign, kind: str, error: str | None = None, **context):
    if kind == "flowcell":
        context["flow_cell_designs"] = session.get_all(
            Q.flow_cell_design.select(archived=False).order_by(models.FlowCellDesign.name)
        )
    if kind == "link":
        context["link_form"] = forms.models.PlanCardLinkForm(design)
    if kind == "details":
        context["arrives_as"] = ARRIVES_AS
        context["library_types"] = list(C.LibraryType)
    # a failed save comes back into the editor, whatever the form targeted
    retarget = {"re_target": f"#plan-card-{design.id}-editor", "re_swap": "innerHTML"} if error else {}
    return responses.htmx_response(
        template="components/design/plan_card_editor.html",
        design=design, kind=kind, error=error, values=context.pop("values", None), **retarget, **context,
    )


def _design(session: SyncSession, pool_design_id: int) -> models.PoolDesign:
    return session.get_one(Q.pool_design.select(id=pool_design_id))


@router.get("/board")
def render_plan_board(
    session: SyncSession = Depends(dependencies.db_session),
    show_done: bool = Query(False),
):
    """The board: one column per stage, one card per pool design that is not on an archived flow cell design."""
    return _board(session, show_done)


@router.get("/editor")
def render_plan_card_editor(
    session: SyncSession = Depends(dependencies.db_session),
    pool_design_id: int = Query(...),
    kind: EditorKind = Query(...),
):
    """A small inline editor for one property of a card."""
    return _editor(session, _design(session, pool_design_id), kind)


@router.post("/move")
def move_plan_card(
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    pool_design_id: int = Query(...),
    column: Literal["heard", "agreed"] = Query(...),
    show_done: bool = Query(False),
):
    """Move a card with nothing linked between the two columns that are set by hand."""
    design = _design(session, pool_design_id)
    if not plan_board.is_manual(design):
        raise exc.BadRequestException("This card follows its linked request or pool. Unlink them to move it by hand.")
    design.plan_stage = plan_board.COLUMN_MANUAL_STAGE[column]
    session.save(design, flush=True)
    return _board(session, _show_done(_form(request), show_done))


@router.post("/quick-add")
def quick_add_plan_card(
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    column: Literal["heard", "agreed"] = Query(...),
):
    """Add a card from a name and its cycles; everything else is filled in on the card."""
    form = _form(request)
    try:
        name = _text(form, "name", NAME_LENGTH)
        if name is None:
            raise ValueError("Give it a name")
        r1, i1, i2, r2 = plan_board.parse_cycles(str(form.get("cycles") or ""))
    except ValueError as e:
        return _board(session, _show_done(form, False), flash=responses.flash(str(e), "error"))
    design = Q.pool_design.create(
        name=name, cycles_r1=r1, cycles_i1=i1, cycles_i2=i2, cycles_r2=r2, num_m_requested_reads=None,
    )
    design.plan_stage = plan_board.COLUMN_MANUAL_STAGE[column]
    session.save(design, flush=True)
    return _board(session, _show_done(form, False))


@router.post("/set-date")
def set_plan_card_date(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int = Query(...)):
    design = _design(session, pool_design_id)
    value = str(_form(request).get("expected_date") or "").strip()
    try:
        design.expected_date = dt.date.fromisoformat(value) if value else None
    except ValueError:
        return _editor(session, design, "date", error="Not a date")
    return _card(session, design.id)


@router.post("/set-todo")
def set_plan_card_todo(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int = Query(...)):
    """Set the to-do (a new text starts unticked); empty removes it."""
    design = _design(session, pool_design_id)
    try:
        next_step = _text(_form(request), "next_step", 256)
    except ValueError as e:
        return _editor(session, design, "todo", error=str(e))
    if next_step != design.next_step:
        design.next_step_done = False
    design.next_step = next_step
    return _card(session, design.id)


@router.post("/toggle-todo")
def toggle_plan_card_todo(session: SyncSession = Depends(dependencies.db_session), pool_design_id: int = Query(...)):
    """Tick the to-do off, or untick it. It stays on the card either way."""
    design = _design(session, pool_design_id)
    if design.next_step is not None:
        design.next_step_done = not design.next_step_done
    return _card(session, design.id)


@router.post("/set-hold")
def set_plan_card_hold(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int = Query(...)):
    """Put on hold with a reason; empty resumes."""
    design = _design(session, pool_design_id)
    try:
        design.hold_reason = _text(_form(request), "hold_reason", 256)
    except ValueError as e:
        return _editor(session, design, "hold", error=str(e))
    return _card(session, design.id)


@router.post("/set-flow-cell")
def set_plan_card_flow_cell(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int = Query(...)):
    """Same as dragging the pool design onto a flow cell design in the Flow Cells tab."""
    design = _design(session, pool_design_id)
    value = str(_form(request).get("flow_cell_design_id") or "").strip()
    if value:
        if not value.isdigit():
            raise exc.BadRequestException("Invalid flow cell design")
        fcd = session.get_one(Q.flow_cell_design.select(id=int(value)))
        design.flow_cell_design_id = fcd.id
    else:
        design.flow_cell_design_id = None
    return _card(session, design.id)


@router.post("/set-links")
def set_plan_card_links(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int = Query(...)):
    """Point the card at a request and/or pool. The request and pool are not changed."""
    design = _design(session, pool_design_id)
    form = _form(request)
    ids: dict[str, int | None] = {}
    for key in ("seq_request_id", "pool_id"):
        value = str(form.get(key) or "").strip()
        if value and not value.isdigit():
            return _editor(session, design, "link", error="Pick from the list")
        ids[key] = int(value) if value else None
    if ids["seq_request_id"] is not None:
        session.get_one(Q.seq_request.select(id=ids["seq_request_id"]))
    if ids["pool_id"] is not None:
        session.get_one(Q.pool.select(id=ids["pool_id"]))
    design.seq_request_id = ids["seq_request_id"]
    design.pool_id = ids["pool_id"]
    session.save(design, flush=True)
    session.expire_all()
    return _board(session, _show_done(form, False))


@router.post("/set-details")
def set_plan_card_details(request: Request, session: SyncSession = Depends(dependencies.db_session), pool_design_id: int = Query(...)):
    """What the card is: name, who from, how it arrives, library type, size, reads and cycles."""
    design = _design(session, pool_design_id)
    form = _form(request)
    try:
        name = _text(form, "name", NAME_LENGTH)
        if name is None:
            raise ValueError("Give it a name")
        contact = _text(form, "contact", 128)
        arrives = str(form.get("submission_type") or "").strip()
        submission_type = C.SubmissionType.get(int(arrives)) if arrives else None
        if submission_type is not None and submission_type not in ARRIVES_AS:
            raise ValueError("Unknown submission type")
        lt = str(form.get("library_type") or "").strip()
        library_type = C.LibraryType.get(int(lt)) if lt else None
        n = str(form.get("num_samples") or "").strip()
        num_samples = int(n) if n else None
        reads = str(form.get("num_m_requested_reads") or "").strip().replace(",", ".")
        num_m_reads = float(reads) if reads else None
        if (num_samples is not None and num_samples < 0) or (num_m_reads is not None and num_m_reads < 0):
            raise ValueError("Numbers cannot be negative")
        r1, i1, i2, r2 = plan_board.parse_cycles(str(form.get("cycles") or ""))
    except (ValueError, KeyError) as e:
        message = str(e) if isinstance(e, ValueError) and "invalid literal" not in str(e) and "could not convert" not in str(e) else "Check the numbers"
        return _editor(session, design, "details", error=message, values=form)

    design.name, design.contact = name, contact
    design.submission_type, design.library_type = submission_type, library_type
    design.num_samples, design.num_m_requested_reads = num_samples, num_m_reads
    design.cycles_r1, design.cycles_i1, design.cycles_i2, design.cycles_r2 = r1, i1, i2, r2
    session.save(design, flush=True)
    return _board(session, _show_done(form, False))


@router.delete("/delete")
def delete_plan_card(
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    pool_design_id: int = Query(...),
):
    """Delete a card (the pool design). Linked requests and pools are not touched."""
    session.delete(_design(session, pool_design_id))
    session.flush()
    return _board(session, _show_done(_form(request), False), flash=responses.flash("Card removed", "success"))
