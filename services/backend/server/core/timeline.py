"""Lab > Timeline: one timeline of events per pool, grouped by experiment, from what the database already records.

An event is a single day (request submitted, samples received, pool stored), a range of days (library prep) or both
(sequencing: started and completed). Nothing here is planned data except sample delivery dates (the existing Event
table); the rest is read from timestamps and the status history (user and worker changes only: migration backfill
and inferred changes are left out, since their time is not when it happened).

The calendar shows one view at a time, each loaded when first picked:
- pools: open work on pools: those not on an experiment, then experiments not sequenced yet (Draft, Loaded,
  Sequencing) with their pools;
- samples: library prep still to do, one row per raw-samples request with libraries not in a pool yet;
- preps: one row per lab prep (the prep, its pools' QC, its libraries' sequencing): those preparing by prep type
  (QC preps, which only quality-control QC-only libraries, in a group of their own),
  the closed ones (completed, archived) in one folded group;
- projects: one row per open project (Processing, Sequenced), grouped: Sequenced (recently), Open (not sequenced
  yet), and Stale (sequenced long ago without their data released, or idle).
Small events, one marker per kind and day on the rows showing their record: comments (on requests, experiments,
lab preps; planning board notes; a pool's and a project's row show their requests'), files uploaded (with the
Bioanalyzer reports of pools, libraries and lanes), QC values entered (value_change: Qubit, fragment sizes, lane QC
and loading; only recorded since 2026-12) and checklist steps checked by hand (request review, experiment). Every view comes whole, with all its events, whatever dates are asked for ("ranged": false, so the calendar loads it
once; the calendar still merges the rows of "ranged" answers, should a view depend on the dates again).
Each view can name its relevant events (EventType.relevant): the legend's switch shows only those, or all."""
import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Literal, cast

import sqlalchemy as sa
from sqlalchemy import orm

from opengsync_db import models, categories as C, localize

from . import responses, plan_board, templates

EventKind = Literal[
    "submitted", "delivery_planned", "accepted", "received", "prep", "pool_stored", "qc",
    "created", "sequencing", "finished", "qc_completed", "project_created", "project_sequenced", "released", "board", "comment",
    "file", "measured", "checked", "samples_stored", "libraries_pooled", "prep_started", "prep_completed",
]


@dataclass(frozen=True)
class EventType:
    label: str
    shape: Literal["point", "range", "both"]
    views: tuple[str, ...]
    """The views (VIEWS) that show it, for the legend."""
    small: bool = False
    """A small marker on the lower lane (comments, uploads, values, checks), not a step."""
    relevant: tuple[str, ...] = ()
    """The views where it is one of the few events that matter there: the legend's Relevant switch shows only those
    (a view without any shows all)."""


View = Literal["pools", "samples", "preps", "projects"]
VIEWS: dict[str, str] = {"pools": "Pools", "samples": "Samples", "preps": "Preps", "projects": "Projects"}


EVENT_TYPES: dict[EventKind, EventType] = {
    "submitted": EventType("Request submitted", "point", ("pools", "samples", "projects")),
    "delivery_planned": EventType("Expected delivery", "point", ("pools", "samples", "projects")),
    "board": EventType("Put on the planning board", "point", ("pools",)),
    "accepted": EventType("Request accepted", "point", ("pools", "samples", "projects"), relevant=("pools", "samples", "projects")),
    "received": EventType("Samples received", "point", ("pools", "samples", "projects"), relevant=("pools",)),
    "samples_stored": EventType("Samples stored", "point", ("samples",), relevant=("samples",)),
    "prep": EventType("Library prep", "range", ("pools", "samples", "preps"), relevant=("pools", "samples", "preps")),
    "prep_started": EventType("Prep started", "point", ("preps",), relevant=("preps",)),
    "libraries_pooled": EventType("Libraries pooled", "point", ("samples", "preps"), relevant=("samples", "preps")),
    "prep_completed": EventType("Prep completed", "point", ("preps",), relevant=("preps",)),
    "pool_stored": EventType("Pool stored", "point", ("pools",)),
    "qc": EventType("Pool QC / dilution", "point", ("pools", "preps")),
    "created": EventType("Experiment created", "point", ("pools",)),
    "sequencing": EventType("Sequencing", "both", ("pools", "preps", "projects"), relevant=("pools", "preps", "projects")),
    "finished": EventType("Request finished", "point", ("pools", "samples", "projects")),
    # a QC-only request is finished by completing its QC prep: for its project what sequencing is for the others
    "qc_completed": EventType("QC completed", "point", ("projects",), relevant=("projects",)),
    "project_created": EventType("Project created", "point", ("projects",)),
    "project_sequenced": EventType("Project sequenced", "point", ("projects",), relevant=("projects",)),
    "released": EventType("Data released", "point", ("projects",), relevant=("projects",)),
    "comment": EventType("Comments", "point", ("pools", "samples", "preps", "projects"), small=True),
    "file": EventType("Files uploaded", "point", ("pools", "samples", "preps"), small=True),
    "measured": EventType("QC values entered", "point", ("pools", "samples", "preps"), small=True),
    "checked": EventType("Checklist steps", "point", ("pools", "samples"), small=True),
}

PREPARED = (
    C.LibraryStatus.STORED, C.LibraryStatus.POOLED, C.LibraryStatus.SEQUENCED, C.LibraryStatus.SHARED,
    C.LibraryStatus.ARCHIVED, C.LibraryStatus.QC_COMPLETED,
)
OPEN_POOL = (C.PoolStatus.DRAFT, C.PoolStatus.SUBMITTED, C.PoolStatus.ACCEPTED, C.PoolStatus.STORED)
OPEN_REQUEST = (C.SeqRequestStatus.SUBMITTED, C.SeqRequestStatus.ACCEPTED, C.SeqRequestStatus.SAMPLES_RECEIVED, C.SeqRequestStatus.PREPARED)
OPEN_EXPERIMENT = (C.ExperimentStatus.DRAFT, C.ExperimentStatus.LOADED, C.ExperimentStatus.SEQUENCING)
NOT_REAL_RUNS = (C.OperationKind.MIGRATION,)
STALE_DAYS = 45
"""Open work with no activity for this long moves to a Stale group (collapsed), so dead ends do not crowd the view."""
PLANNED_KINDS = ("delivery_planned",)
"""Plans, not activity."""
NOTE_KINDS = ("comment", "file", "measured", "checked")
"""Small events (remarks, uploads, measurements, checks), not steps: left out where a closed row's end is taken
from its last event."""
AUTO_COMMENTS = frozenset(f"Request {r.label}{icon}" for r in C.RequestResponse for icon in ("", f" {r.icon}"))
"""What accepting, rejecting or sending back a request writes as its comment when nothing was added: the status
change is an event already, so these are left out (those with a comment added are kept)."""

ShowKind = Literal["project", "experiment", "pool", "prep", "request"]
SHOW_KINDS: dict[str, str] = {"project": "Project", "experiment": "Experiment", "pool": "Pool", "prep": "Lab prep", "request": "Request"}
"""What can be shown on its own (show): a link on its page, later search results. Its row's id is "<kind>-<id>"."""


def _day(ts: dt.datetime | None) -> dt.date | None:
    return localize(ts).date() if ts is not None else None


def _short(date: dt.date) -> str:
    return f"{date.day} {date:%b}"


def _plural(n: int, word: str) -> str:
    if n == 1:
        return f"{n} {word}"
    return f"{n} {word[:-1]}ies" if word.endswith("y") and word[-2:-1] not in "aeiou" else f"{n} {word}s"


def _span(a: dt.date, b: dt.date) -> str:
    return _short(a) if a == b else f"{_short(a)} – {_short(b)}"


def _reads(value: float | None) -> str:
    if value is None or value != value:
        return "reads?"
    if value >= 1000:
        return f"{value / 1000:.1f}".removesuffix(".0") + " B"
    return f"{value:g} M"


@dataclass
class Event:
    kind: EventKind
    start: dt.date
    end: dt.date | None
    """None: a single day; else the last day (inclusive)."""
    title: str
    done_fraction: float | None = None
    ongoing: bool = False
    """A range still under way: its end is today, not a recorded date."""
    details: list[tuple[str, str]] = field(default_factory=list)
    """Label and value pairs for the event's hover card."""
    url: str | None = None
    link: str | None = None
    """What url opens, e.g. "Open lab prep"."""
    key: str | None = None
    """Tells apart events of one kind on one day (e.g. two dilutions)."""

    def as_json(self, today: dt.date) -> dict:
        return {
            "kind": self.kind, "label": EVENT_TYPES[self.kind].label, "start": self.start.isoformat(), "end": self.end.isoformat() if self.end else None,
            "title": self.title, "done": (self.end or self.start) <= today and not self.ongoing, "ongoing": self.ongoing,
            "done_fraction": self.done_fraction, "certainty": None, "late_from": None,
            "details": [[k, v] for k, v in self.details if v], "url": self.url, "link": self.link, "small": EVENT_TYPES[self.kind].small,
            "key": self.key or f"{self.kind}|{self.start.isoformat()}",
        }


def _point(kind: EventKind, day: dt.date, detail: str = "", **kwargs) -> Event:
    return Event(kind, day, None, f"{EVENT_TYPES[kind].label}: {_short(day)}{detail}", **kwargs)


def _user(first: str | None, last: str | None) -> str:
    return " ".join(filter(None, [first, last]))


@dataclass
class Period:
    """A stretch a row was open (active), worked out from its events and status history, not stored: drawn as a
    band behind its events. A project closes when its data is released and opens again with a new request."""
    start: dt.date
    end: dt.date
    ongoing: bool
    opened: str
    closed: str | None = None
    by: str | None = None
    """The kind of the event that opened it (pools, raw-samples requests, experiments): the calendar shows that event
    even when the legend's switch shows only relevant ones."""

    def as_json(self) -> dict:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), "ongoing": self.ongoing, "opened": self.opened,
                "closed": self.closed, "by": self.by}


Mark = tuple[dt.datetime, bool, str, bool]
"""(when, opens, why, approximate): an approximate closing only says the record was closed by then (e.g. found
Delivered when the status history began), so the stretch ends at its last event before it."""


def _periods(marks: list[Mark], still_open: bool, today: dt.date, event_days: list[dt.date]) -> list[Period]:
    """Open stretches from marks: the first opening while closed starts one, the first closing while open ends it;
    later openings and closings in between change nothing. One still open at the end runs to today if the record is
    still open, else (closed without a mark) to its last event."""
    def last_event(start: dt.date, by: dt.date | None) -> dt.date:
        return max((d for d in event_days if start <= d and (by is None or d <= by)), default=start)

    periods: list[Period] = []
    start: tuple[dt.date, str] | None = None
    for ts, opens, why, approximate in sorted(marks, key=lambda m: (m[0], m[1])):
        day = _day(ts)
        if day is None:
            continue
        if opens and start is None:
            start = (day, why)
        elif not opens and start is not None:
            end = last_event(start[0], day) if approximate else max(start[0], day)
            periods.append(Period(start[0], end, False, start[1], why))
            start = None
    if start is not None:
        if still_open:
            periods.append(Period(start[0], max(start[0], today), True, start[1]))
        else:
            periods.append(Period(start[0], last_event(start[0], None), False, start[1], "closed (date not recorded)"))
    return periods


def _open_since(events: list["Event"], kinds: tuple[EventKind, ...], today: dt.date) -> list[Period]:
    """Open work (pools, raw-samples requests, experiments): open from its first event of the given kinds (the
    first kind found wins), still open today."""
    for kind in kinds:
        days = [e.start for e in events if e.kind == kind]
        if days:
            first = min(days)
            return [Period(first, max(first, today), True, EVENT_TYPES[kind].label + (" (first)" if len(days) > 1 else ""), by=kind)]
    return []


def _open_until(events: list["Event"], kinds: tuple[EventKind, ...], still_open: bool, closes: tuple[dt.date, str] | None, today: dt.date) -> list[Period]:
    """Like _open_since, for a record that may be closed: up to today while still open, else up to closes (day,
    why) or, without one, its last event."""
    periods = _open_since(events, kinds, today)
    if still_open or not periods:
        return periods
    start, opened = periods[0].start, periods[0].opened
    if closes is None:
        last = max(((e.end or e.start) for e in events if e.kind not in PLANNED_KINDS + NOTE_KINDS and e.start >= start), default=start)
        closes = (last, "closed (date not recorded)")
    return [Period(start, max(start, min(closes[0], today)), False, opened, closes[1])]


def _last_activity(row: "Row", today: dt.date) -> dt.date | None:
    """The latest day something happened to a row: its events (the start of one under way; plans do not count)
    and row.activity."""
    days = [row.activity] if row.activity else []
    for e in row.events:
        if e.kind not in PLANNED_KINDS:
            days.append(e.start if e.ongoing else (e.end or e.start))
    days = [d for d in days if d <= today]
    return max(days, default=None)


def _split_stale(rows: list["Row"], today: dt.date) -> tuple[list["Row"], list["Row"]]:
    """(active, stale): stale rows had no activity for STALE_DAYS, or none recorded at all; their sub says since
    when."""
    active, stale = [], []
    for row in rows:
        last = _last_activity(row, today)
        if last is not None and (today - last).days < STALE_DAYS:
            active.append(row)
        else:
            row.sub = " · ".join(filter(None, [row.sub, f"idle since {_short(last)} {last.year}" if last else "no activity recorded"]))
            stale.append(row)
    return active, stale


def _stale_group(view: str, rows: list["Row"], noun: str, title: str = f"Stale: no activity for {STALE_DAYS} days",
                 clear: str = "finish, archive or delete them to clear this list") -> "Group":
    return Group(
        id=f"stale-{view}", title=title, url=None, noun=noun if view == "preps" else "",
        sub=f"{_plural(len(rows), noun)} · {clear}", sort="", folded=True, rows=rows,
    )


def _pooled(session: Any, owner: Any, ids: set[int]) -> dict[tuple[int, dt.date], set[int]]:
    """Libraries changed to Pooled (status history, so since 2026-10-17) per owner (owner: Library.seq_request_id or
    Library.lab_prep_id) and day."""
    L, SC, R = models.Library, models.StatusChange, models.OperationRun
    pooled: dict[tuple[int, dt.date], set[int]] = defaultdict(set)
    for owner_id, library_id, ts in session.execute(
        sa.select(owner, L.id, SC.timestamp_utc)
        .join(SC, sa.and_(SC.entity_type == "library", SC.entity_id == L.id)).join(R, R.id == SC.run_id)
        .where(owner.in_(ids), SC.to_status == C.LibraryStatus.POOLED.id, SC.from_status.isnot(None))
        .where(SC.inferred.is_(False), R.inferred.is_(False), R.kind.not_in(NOT_REAL_RUNS))
    ) if ids else []:
        if (day := _day(ts)) is not None:
            pooled[(owner_id, day)].add(library_id)
    return pooled


def _pooled_events(pooled: dict[tuple[int, dt.date], set[int]], owner_id: int, of: str, url: str, link: str, about: list[tuple[str, str]]) -> list[Event]:
    """A "Libraries pooled" event per day for one owner (of: its name, in the title)."""
    return [
        _point("libraries_pooled", day, f" ({_plural(len(members), 'library')}, {of})", key=f"libraries_pooled|{of}|{day}", url=url, link=link,
               details=about + [("Libraries pooled", _plural(len(members), "library"))])
        for (owner, day), members in sorted(pooled.items()) if owner == owner_id
    ]


def _status_badge(status: Any) -> str:
    """The status pill of the tables (components/status_badge.jinja2), same colours, as HTML."""
    return str(getattr(templates.j2.env.get_template("components/status_badge.jinja2").module, "status_badge")(status)).strip()


def _last_sequenced(events: list["Event"]) -> dt.date | None:
    """A project's latest sequencing event: set to Sequenced, or one of its experiments' runs completed."""
    return max([e.start for e in events if e.kind == "project_sequenced"]
               + [e.end for e in events if e.kind == "sequencing" and not e.ongoing and e.end is not None], default=None)


def _library_types(libraries: list) -> list[dict]:
    """Libraries (with .type and .mux_type) counted by type and multiplexing, the most first."""
    counts: dict[tuple, int] = defaultdict(int)
    for lib in libraries:
        counts[(lib.type, lib.mux_type)] += 1
    return [
        {"type": t.abbreviation, "type_label": t.label, "mux": m.abbreviation if m else None, "mux_label": m.label if m else None, "n": n}
        for (t, m), n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][0].label))
    ]


def _listed(items: list[str], n: int = 6) -> str:
    return ", ".join(items[:n]) + (f" and {len(items) - n} more" if len(items) > n else "")


@dataclass
class Note:
    """One entry of a small event's card: when, who, what."""
    when: dt.datetime
    author: str
    text: str


SMALL_NOUNS: dict[EventKind, str] = {"comment": "comment", "file": "file", "measured": "QC value", "checked": "checklist step"}

CHECKLIST_STEPS = {
    "auth_form_checked": "Check Sequencing Authorization Form", "check_comments": "Check Comments",
    "check_contacts": "Check Submission Contacts", "check_libraries": "Check Libraries", "check_multiplexing": "Check Multiplexing",
    "check_overview": "Check Overview", "check_share_emails": "Check Data Share Emails",
    "check_submission_date": "Check Specified Submission Date", "index_check": "Check Index Orientations",
    "samples_checked": "Check Sample Names and Annotations", "submission_layout_checked": "Check Sample Submission Layout",
    "technical_requirements": "Check Technical Requirements", "check_barcode_clashes": "Check Barcode Clashes",
}
"""The steps' titles on the checklists (templates/components/checklists/)."""

MEASURED: dict[str, tuple[str, str]] = {
    "qubit_concentration": ("Qubit", "ng/µL"), "original_qubit_concentration": ("Lane QC Qubit", "ng/µL"),
    "sequencing_qubit_concentration": ("Loading Qubit", "ng/µL"), "avg_fragment_size": ("Fragment size", "bp"),
}
"""The value_change columns shown, with their label and unit (ba_report_id is shown as the report's file)."""


def _notes(session: Any, model: type[models.Comment] | type[models.TODOComment], column: Any, ids: set[int]) -> dict[int, list[Note]]:
    """Comments (model: Comment, or TODOComment for planning board notes) per record (column: what they are on),
    oldest first, without AUTO_COMMENTS."""
    if not ids:
        return {}
    U = models.User
    notes: dict[int, list[Note]] = defaultdict(list)
    for owner, text, ts, first, last in session.execute(
        sa.select(column, model.text, model.timestamp_utc, U.first_name, U.last_name)
        .join(U, U.id == model.author_id).where(column.in_(ids)).order_by(model.timestamp_utc)
    ):
        if (text := (text or "").strip()) and text not in AUTO_COMMENTS:
            notes[owner].append(Note(ts, _user(first, last), text))
    return notes


def _file_notes(session: Any, *pairs: sa.Select) -> dict[int, list[Note]]:
    """Files per record, from selects of (record id, file id): files on the record (media_file.<x>_id) and
    Bioanalyzer reports of its pools, libraries or lanes (<table>.ba_report_id); each file once per record."""
    links = {(owner, file_id) for select in pairs for owner, file_id in session.execute(select) if owner is not None and file_id is not None}
    if not links:
        return {}
    MF, U = models.MediaFile, models.User
    files = {f.id: f for f in session.execute(
        sa.select(MF.id, MF.name, MF.extension, MF.type, MF.timestamp_utc, U.first_name, U.last_name)
        .outerjoin(U, U.id == MF.uploader_id).where(MF.id.in_({file_id for _, file_id in links}))
    )}
    notes: dict[int, list[Note]] = defaultdict(list)
    for owner, file_id in sorted(links, key=lambda link: (link[0], files[link[1]].timestamp_utc if link[1] in files else 0)):
        if (f := files.get(file_id)) is not None:
            notes[owner].append(Note(f.timestamp_utc, _user(f.first_name, f.last_name), f"{f.type.label}: {f.name}{f.extension}"))
    return notes


def _value_notes(session: Any, entity_type: str, owners: sa.Select, noun: str) -> dict[int, list[Note]]:
    """Measured values (value_change, MEASURED) of records of one table, per the record they belong to (owners:
    a select of (entity id, owner id, entity name)); one entry per run and value: "Qubit 3.2 ng/µL (pool X)", or
    for several "Qubit of 24 libraries: 1.1–8.4 ng/µL"."""
    from opengsync_db.transitions.registry import registry
    operations = registry().operations
    VC, R, U = models.ValueChange, models.OperationRun, models.User
    of = owners.subquery()
    entity_id, owner_id, name = of.c[0], of.c[1], of.c[2]
    groups: dict[tuple[int, int, str], list] = defaultdict(list)
    names: dict[int, str] = {}
    for row in session.execute(
        sa.select(VC.entity_id, VC.attribute, VC.new_value, VC.run_id, VC.timestamp_utc, R.operation, U.first_name, U.last_name,
                  owner_id.label("owner"), name.label("name"))
        .join(of, entity_id == VC.entity_id).join(R, R.id == VC.run_id).outerjoin(U, U.id == R.actor_id)
        .where(VC.entity_type == entity_type, VC.attribute.in_(set(MEASURED)))
        .order_by(VC.timestamp_utc)
    ):
        names[row.entity_id] = row.name
        groups[(row.owner, row.run_id, row.attribute)].append(row)
    notes: dict[int, list[Note]] = defaultdict(list)
    for (owner, _, attribute), rows in groups.items():
        label, unit = MEASURED[attribute]
        values = sorted(float(r.new_value) for r in rows if r.new_value is not None)
        fmt = lambda v: f"{v:g}"  # noqa: E731
        if len(rows) == 1:
            text = f"{label} {fmt(values[0])} {unit} ({names[rows[0].entity_id]})" if values else f"{label} cleared ({names[rows[0].entity_id]})"
        else:
            span = (fmt(values[0]) if values[0] == values[-1] else f"{fmt(values[0])}–{fmt(values[-1])}") if values else "cleared"
            text = f"{label} of {_plural(len(rows), noun)}: {span} {unit if values else ''}".rstrip()
        operation = operations.get(rows[0].operation)
        who = _user(rows[0].first_name, rows[0].last_name) or "System"
        notes[owner].append(Note(rows[0].timestamp_utc, f"{who} ({operation.label if operation else rows[0].operation})", text))
    for owner in notes:
        notes[owner].sort(key=lambda n: n.when)
    return notes


def _check_notes(session: Any, column: Any, ids: set[int]) -> dict[int, list[Note]]:
    """Checklist steps checked or unchecked by hand (checklist_log) per record (column: seq_request_id or
    experiment_id)."""
    if not ids:
        return {}
    CL, U = models.ChecklistLog, models.User
    notes: dict[int, list[Note]] = defaultdict(list)
    for owner, step, checked, ts, first, last in session.execute(
        sa.select(column, CL.step, CL.checked, CL.timestamp_utc, U.first_name, U.last_name)
        .outerjoin(U, U.id == CL.actor_id).where(column.in_(ids)).order_by(CL.timestamp_utc)
    ):
        title = CHECKLIST_STEPS.get(step, step.replace("_", " ").capitalize())
        notes[owner].append(Note(ts, _user(first, last), f"{'✓' if checked else 'Unchecked:'} {title}"))
    return notes


def _merge_notes(*parts: dict[int, list[Note]]) -> dict[int, list[Note]]:
    merged: dict[int, list[Note]] = defaultdict(list)
    for part in parts:
        for owner, notes in part.items():
            merged[owner] += notes
    for notes in merged.values():
        notes.sort(key=lambda n: n.when)
    return merged


def _clip(text: str, n: int = 400) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _small_events(kind: EventKind, notes: list[Note], on: str, url: str, link: str) -> list[Event]:
    """A small event per day with notes of one kind on one record (on: what it is, e.g. "BSR_0417", named in the
    card's link); its card lists them (who and when, then what)."""
    by_day: dict[dt.date, list[Note]] = defaultdict(list)
    for note in notes:
        if (day := _day(note.when)) is not None:
            by_day[day].append(note)
    return [
        Event(
            kind, day, None, f"{_plural(len(day_notes), SMALL_NOUNS[kind])} on {on}, {_short(day)}: {_clip(day_notes[0].text, 80)}",
            details=[(f"{n.author or 'Someone'}, {localize(n.when):%H:%M}", _clip(n.text)) for n in day_notes],
            url=url, link=f"{link} {on}", key=f"{kind}|{on}|{day.isoformat()}",
        )
        for day, day_notes in sorted(by_day.items())
    ]


def _comment_events(notes: list[Note], on: str, url: str, link: str) -> list[Event]:
    return _small_events("comment", notes, on, url, link)


@dataclass
class Row:
    id: str
    title: str
    url: str
    sub: str
    num_libraries: int
    num_prepared: int
    customer_pool: bool
    pool_type: str | None = None
    """internal, external (made by the customer) or custom; None for a request row."""
    events: list[Event] = field(default_factory=list)
    periods: list[Period] = field(default_factory=list)
    sort: str = ""
    activity: dt.date | None = None
    """Latest activity besides its events (status changes, files, board notes); see _last_activity."""
    identifier: str | None = None
    """Shown apart, before the title (projects: BSA_1139)."""
    status: str | None = None
    """Its status pill (HTML, _status_badge), before the details line and in its card's head."""
    card: list[tuple[str, str]] | None = None
    """What its name's hover card lists (projects: status, people, when opened, samples, libraries, ...)."""
    library_types: list[dict] | None = None
    """Its libraries by type and multiplexing, for the card's pills as in the library tables: {type, type_label, mux,
    mux_label, n}, the most first."""
    assignees: list[dict] | None = None
    """Who is assigned (projects): {id, name, initials}; None: nobody can be."""
    assign_url: str | None = None
    """The URLs (un)assigning the user asking (the project routes the dashboard uses too)."""
    unassign_url: str | None = None

    def as_json(self, today: dt.date) -> dict:
        return {
            "id": self.id, "title": self.title, "url": self.url, "sub": self.sub, "identifier": self.identifier, "status": self.status,
            "card": [[k, v] for k, v in self.card if v] if self.card is not None else None, "library_types": self.library_types,
            "assignees": self.assignees, "assign_url": self.assign_url, "unassign_url": self.unassign_url,
            "num_libraries": self.num_libraries, "num_prepared": self.num_prepared, "customer_pool": self.customer_pool,
            "pool_type": self.pool_type, "sort": self.sort, "note": "", "late": False, "events": [e.as_json(today) for e in sorted(self.events, key=lambda e: e.start)],
            "periods": [p.as_json() for p in self.periods],
        }


@dataclass
class Group:
    id: str
    title: str
    url: str | None
    sub: str
    sort: str
    run: dt.date | None = None
    unplanned: bool = False
    headless: bool = False
    """Rows only (no group header row): the samples and projects views."""
    noun: str = ""
    """What a row is ("prep"), for the count the calendar shows once it merged the rows of several answers."""
    folded: bool = False
    """Collapsed until opened (the Stale group)."""
    events: list[Event] = field(default_factory=list)
    periods: list[Period] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)

    def span(self) -> tuple[dt.date, dt.date] | None:
        days = [d for e in self.events + [e for r in self.rows for e in r.events] for d in (e.start, e.end or e.start)]
        return (min(days), max(days)) if days else None

    def as_json(self, today: dt.date) -> dict:
        return {
            "id": self.id, "title": self.title, "url": self.url, "sub": self.sub, "sort": self.sort,
            "unplanned": self.unplanned, "num_late": 0, "headless": self.headless, "noun": self.noun, "folded": self.folded, "run": self.run.isoformat() if self.run else None,
            "events": [e.as_json(today) for e in self.events], "periods": [p.as_json() for p in self.periods],
            "rows": [r.as_json(today) for r in self.rows],
        }


def _status_times(session: Any, entity_type: str, ids: set[int]) -> dict[tuple[int, int | None], dt.date]:
    """Latest day each record reached each status (the change made by a user or a worker; None: created)."""
    if not ids:
        return {}
    SC, R = models.StatusChange, models.OperationRun
    rows = session.execute(
        sa.select(SC.entity_id, SC.from_status, SC.to_status, sa.func.max(SC.timestamp_utc))
        .join(R, R.id == SC.run_id)
        .where(SC.entity_type == entity_type, SC.entity_id.in_(ids))
        .where(SC.inferred.is_(False), R.inferred.is_(False), R.kind.not_in(NOT_REAL_RUNS))
        .group_by(SC.entity_id, SC.from_status, SC.to_status)
    ).all()
    times: dict[tuple[int, int | None], dt.date] = {}
    for entity_id, from_status, to_status, ts in rows:
        key = (entity_id, None if from_status is None else to_status)
        day = _day(ts)
        if day is not None and (key not in times or day > times[key]):
            times[key] = day
    return times


def _status_history(session: Any, entity_type: str, ids: set[int], baseline: bool = False) -> dict[int, list[tuple[int | None, int, dt.datetime]]]:
    """Every change (from, to, when) per record, oldest first; same filter as _status_times. With baseline, also the
    status each record had when the history began (the migration's rows without a from status)."""
    if not ids:
        return {}
    SC, R = models.StatusChange, models.OperationRun
    history: dict[int, list[tuple[int | None, int, dt.datetime]]] = defaultdict(list)
    for entity_id, from_status, to_status, ts in session.execute(
        sa.select(SC.entity_id, SC.from_status, SC.to_status, SC.timestamp_utc)
        .join(R, R.id == SC.run_id)
        .where(SC.entity_type == entity_type, SC.entity_id.in_(ids))
        .where(SC.inferred.is_(False), R.inferred.is_(False))
        .where(sa.or_(R.kind.not_in(NOT_REAL_RUNS), SC.from_status.is_(None)) if baseline else R.kind.not_in(NOT_REAL_RUNS))
        .order_by(SC.timestamp_utc)
    ):
        history[entity_id].append((from_status, to_status, ts))
    return history


# requests that got past acceptance (for those accepted before the status history began)
PAST_ACCEPTED = (
    C.SeqRequestStatus.ACCEPTED, C.SeqRequestStatus.SAMPLES_RECEIVED, C.SeqRequestStatus.PREPARED,
    C.SeqRequestStatus.DATA_PROCESSING, C.SeqRequestStatus.FINISHED, C.SeqRequestStatus.ARCHIVED,
)
OPEN_PROJECT = (C.ProjectStatus.PROCESSING, C.ProjectStatus.SEQUENCED)


class _Loader:
    def __init__(self, session: Any, today: dt.date, user_id: int | None = None):
        self.session = session
        self.today = today
        self.user_id = user_id
        """The user asking: project rows come with the URLs (un)assigning them."""

    def small_events(self, url_of: dict[int, tuple[str, str, str]], files_tab: tuple[str, str] | None = None,
                     **notes: dict[int, list[Note]]) -> dict[int, list[Event]]:
        """Small events per record from notes per kind (comment=, file=, measured=, checked=); url_of: record id ->
        (what it is, its page, the link's text). files_tab: (the id of the page's tab with the files, the link's
        text): the files' events open it (the pages open the tab named in the URL's hash, static/js/nav.js)."""
        events: dict[int, list[Event]] = defaultdict(list)
        for kind, by_owner in notes.items():
            for owner, owner_notes in by_owner.items():
                if owner in url_of:
                    on, url, link = url_of[owner]
                    if kind == "file" and files_tab is not None:
                        url, link = f"{url}#{files_tab[0]}", files_tab[1]
                    events[owner] += _small_events(cast(EventKind, kind), owner_notes, on, url, link)
        return events

    def request_batches(self, requests: list[models.SeqRequest]) -> dict[int, list[Event]]:
        """Per request, a day's batch of its samples stored (their stored time) and of its libraries pooled (changes
        to Pooled in the status history, so only since 2026-10-17), with how many."""
        session, ids = self.session, {r.id for r in requests}
        S, SL, L = models.Sample, models.links.SampleLibraryLink, models.Library
        stored: dict[tuple[int, dt.date], set[int]] = defaultdict(set)
        for request_id, sample_id, ts in session.execute(
            sa.select(L.seq_request_id, S.id, S.timestamp_stored_utc).distinct()
            .join(SL, SL.sample_id == S.id).join(L, L.id == SL.library_id)
            .where(L.seq_request_id.in_(ids), S.timestamp_stored_utc.isnot(None))
        ):
            if (day := _day(ts)) is not None:
                stored[(request_id, day)].add(sample_id)
        pooled = _pooled(session, L.seq_request_id, ids)
        by_id = {r.id: r for r in requests}
        events: dict[int, list[Event]] = defaultdict(list)
        for kind, batches, noun in (("samples_stored", stored, "sample"), ("libraries_pooled", pooled, "library")):
            for (request_id, day), members in sorted(batches.items()):
                request = by_id[request_id]
                events[request_id].append(_point(
                    cast(EventKind, kind), day, f" ({_plural(len(members), noun)}, {request.identifier})", key=f"{kind}|{request_id}|{day}",
                    url=str(responses.url_for("seq_request_page", seq_request_id=request_id)), link="Open request",
                    details=[("Request", f"{request.identifier} {request.name}"), (EVENT_TYPES[cast(EventKind, kind)].label, _plural(len(members), noun))],
                ))
        return events

    def request_extras(self, requests: list[models.SeqRequest]) -> dict[int, list[Event]]:
        """Files, checklist steps and the measured values of their samples and libraries, and the batches of samples
        stored and libraries pooled (request_batches), per request."""
        if not requests:
            return {}
        session, ids = self.session, {r.id for r in requests}
        MF, L, S, SL = models.MediaFile, models.Library, models.Sample, models.links.SampleLibraryLink
        batches = self.request_batches(requests)
        small = self.small_events(
            {r.id: (r.identifier, str(responses.url_for("seq_request_page", seq_request_id=r.id)), "Open request") for r in requests},
            files_tab=("seq_request-files-tab", "Open the files of request"),
            file=_file_notes(session, sa.select(MF.seq_request_id, MF.id).where(MF.seq_request_id.in_(ids))),
            checked=_check_notes(session, models.ChecklistLog.seq_request_id, ids),
            measured=_merge_notes(
                _value_notes(session, "sample", sa.select(S.id, L.seq_request_id, S.name).distinct()
                             .join(SL, SL.sample_id == S.id).join(L, L.id == SL.library_id).where(L.seq_request_id.in_(ids)), "sample"),
                _value_notes(session, "library", sa.select(L.id, L.seq_request_id, L.name).where(L.seq_request_id.in_(ids)), "library"),
            ),
        )
        return {r: small.get(r, []) + batches.get(r, []) for r in ids}

    def experiment_extras(self, experiments: list[models.Experiment]) -> dict[int, list[Event]]:
        """Files (lane pooling table, loading checklist, QC reports; lanes' Bioanalyzer reports), checklist steps
        and lane values (lane QC, loading), per experiment."""
        if not experiments:
            return {}
        session, ids = self.session, {e.id for e in experiments}
        MF, LN = models.MediaFile, models.Lane
        return self.small_events(
            {e.id: (e.name, str(responses.url_for("experiment_page", experiment_id=e.id)), "Open experiment") for e in experiments},
            files_tab=("experiment-files-tab", "Open the files of experiment"),
            file=_file_notes(session, sa.select(MF.experiment_id, MF.id).where(MF.experiment_id.in_(ids)),
                             sa.select(LN.experiment_id, LN.ba_report_id).where(LN.experiment_id.in_(ids))),
            checked=_check_notes(session, models.ChecklistLog.experiment_id, ids),
            measured=_value_notes(session, "lane", sa.select(LN.id, LN.experiment_id, sa.literal("lane ") + sa.cast(LN.number, sa.String))
                                  .where(LN.experiment_id.in_(ids)), "lane"),
        )

    def prep_extras(self, preps: list[models.LabPrep]) -> dict[int, list[Event]]:
        """Files (prep table, Bioanalyzer reports of the prep, its libraries and pools) and the measured values of
        its libraries and pools, per prep."""
        if not preps:
            return {}
        session, ids = self.session, {p.id for p in preps}
        MF, L, P = models.MediaFile, models.Library, models.Pool
        return self.small_events(
            {p.id: (p.name, str(responses.url_for("lab_prep_page", lab_prep_id=p.id)), "Open lab prep") for p in preps},
            files_tab=("files-tab", "Open the files of lab prep"),
            file=_file_notes(session, sa.select(MF.lab_prep_id, MF.id).where(MF.lab_prep_id.in_(ids)),
                             sa.select(L.lab_prep_id, L.ba_report_id).where(L.lab_prep_id.in_(ids)),
                             sa.select(P.lab_prep_id, P.ba_report_id).where(P.lab_prep_id.in_(ids))),
            measured=_merge_notes(
                _value_notes(session, "library", sa.select(L.id, L.lab_prep_id, L.name).where(L.lab_prep_id.in_(ids)), "library"),
                _value_notes(session, "pool", sa.select(P.id, P.lab_prep_id, P.name).where(P.lab_prep_id.in_(ids)), "pool"),
            ),
        )

    def pool_extras(self, pools: list[models.Pool]) -> dict[int, list[Event]]:
        """Its Bioanalyzer report and measured values, per pool."""
        if not pools:
            return {}
        session, ids = self.session, {p.id for p in pools}
        P = models.Pool
        return self.small_events(
            {p.id: (p.name, str(responses.url_for("pool_page", pool_id=p.id)), "Open pool") for p in pools},
            files_tab=("ba_report-tab", "Open the BA report of pool"),
            file=_file_notes(session, sa.select(P.id, P.ba_report_id).where(P.id.in_(ids))),
            measured=_value_notes(session, "pool", sa.select(P.id, P.id, P.name).where(P.id.in_(ids)), "pool"),
        )

    def pool_rows(self, pools: list[models.Pool], drafts: bool = False) -> list[Row]:
        """A row per pool: its request's events, its libraries' preps, stored, QC dilutions. Pools of a customer's
        draft request are left out unless drafts."""
        session = self.session
        pool_ids = {p.id for p in pools}
        libraries = session.execute(
            sa.select(models.Library.pool_id, models.Library.status, models.Library.lab_prep_id, models.Library.seq_request_id,
                      models.Library.type, models.Library.mux_type)
            .where(models.Library.pool_id.in_(pool_ids))
        ).all() if pool_ids else []
        by_pool: dict[int, list] = defaultdict(list)
        for lib in libraries:
            by_pool[lib.pool_id].append(lib)
        request_ids = {p.seq_request_id for p in pools if p.seq_request_id} | {lib.seq_request_id for lib in libraries}
        requests = {r.id: r for r in session.scalars(sa.select(models.SeqRequest).where(models.SeqRequest.id.in_(request_ids)))} if request_ids else {}
        delivery = {
            e.id: e for e in session.scalars(sa.select(models.Event).where(models.Event.id.in_(
                {r.sample_submission_event_id for r in requests.values() if r.sample_submission_event_id})))
        } if requests else {}
        request_times = _status_times(session, "seq_request", set(requests))
        request_notes = _notes(session, models.Comment, models.Comment.seq_request_id, set(requests))
        prep_ids = {lib.lab_prep_id for lib in libraries if lib.lab_prep_id}
        preps = {p.id: p for p in session.scalars(sa.select(models.LabPrep).where(models.LabPrep.id.in_(prep_ids)))} if prep_ids else {}
        prep_times = _status_times(session, "lab_prep", prep_ids)
        pool_changed: dict[int, dt.date] = {}
        pool_times = _status_times(session, "pool", pool_ids)
        for (pool_id, _), day in pool_times.items():
            pool_changed[pool_id] = max(day, pool_changed.get(pool_id, day))
        D, U = models.PoolDilution, models.User
        dilutions: dict[int, list] = defaultdict(list)
        if pool_ids:
            for d in session.execute(
                sa.select(D.id, D.pool_id, D.identifier, D.timestamp_utc, D.qubit_concentration, D.volume_ul, U.first_name, U.last_name)
                .outerjoin(U, U.id == D.operator_id).where(D.pool_id.in_(pool_ids)).order_by(D.timestamp_utc)
            ):
                dilutions[d.pool_id].append(d)

        # for the name's hover card: people, the request's group and assignees, experiments, the pools cloned from
        user_ids = {p.owner_id for p in pools} | {r.requestor_id for r in requests.values()}
        people = {u.id: u.name for u in session.scalars(sa.select(U).where(U.id.in_(user_ids)))} if user_ids else {}
        group_ids = {r.group_id for r in requests.values() if r.group_id}
        group_names = dict(session.execute(sa.select(models.Group.id, models.Group.name).where(models.Group.id.in_(group_ids))).all()) if group_ids else {}
        RAL = models.links.SeqRequestAssigneeLink
        request_assignees: dict[int, list[str]] = defaultdict(list)
        for request_id, first, last in session.execute(
            sa.select(RAL.seq_request_id, U.first_name, U.last_name).join(U, U.id == RAL.user_id)
            .where(RAL.seq_request_id.in_(set(requests))).order_by(U.first_name, U.last_name)
        ) if requests else []:
            request_assignees[request_id].append(f"{first} {last}")
        experiment_ids = {p.experiment_id for p in pools if p.experiment_id}
        experiments = {e.id: e for e in session.scalars(sa.select(models.Experiment).where(models.Experiment.id.in_(experiment_ids)))} if experiment_ids else {}
        original_ids = {p.original_pool_id for p in pools if p.original_pool_id}
        originals = dict(session.execute(sa.select(models.Pool.id, models.Pool.name).where(models.Pool.id.in_(original_ids))).all()) if original_ids else {}

        extras = self.pool_extras(pools)
        rows = []
        for pool in pools:
            libs = by_pool.get(pool.id, [])
            libs = [lib for lib in libs if lib.status not in (C.LibraryStatus.FAILED, C.LibraryStatus.REJECTED, C.LibraryStatus.REMOVED)]
            lib_requests = {lib.seq_request_id for lib in libs}
            request = requests.get(pool.seq_request_id) if pool.seq_request_id else (requests.get(next(iter(lib_requests))) if len(lib_requests) == 1 else None)
            if not drafts and request is not None and request.status == C.SeqRequestStatus.DRAFT:
                continue    # the customer's draft: not the lab's work until submitted
            customer_pool = pool.type == C.PoolType.EXTERNAL or (request is not None and request.submission_type == C.SubmissionType.POOLED_LIBRARIES)
            row = Row(
                pool_type=pool.type.label.lower(),
                id=f"pool-{pool.id}", title=pool.name, url=str(responses.url_for("pool_page", pool_id=pool.id)),
                sub=" · ".join(filter(None, [
                    request.identifier if request else (f"{len(lib_requests)} requests" if lib_requests else None),
                    _reads(pool.num_m_reads_requested),
                ])),
                status=_status_badge(pool.status),
                num_libraries=len(libs), num_prepared=sum(1 for lib in libs if lib.status in PREPARED), customer_pool=customer_pool,
                activity=pool_changed.get(pool.id),
            )
            if request is not None:
                row.events += self.request_events(request, request_times, delivery)
                row.events += self.request_comments(request, request_notes)
            if not customer_pool:
                for prep_id in sorted({lib.lab_prep_id for lib in libs if lib.lab_prep_id}):
                    if (event := self.prep_event(preps.get(prep_id), prep_times, libs)) is not None:
                        row.events.append(event)
            pool_url = str(responses.url_for("pool_page", pool_id=pool.id))
            pool_details = [("Pool", pool.name), ("Type", pool.type.label), ("Status", pool.status.label),
                            ("Reads requested", _reads(pool.num_m_reads_requested)),
                            ("Libraries", f"{row.num_prepared} of {len(libs)} prepared" if libs and not customer_pool else str(len(libs)))]
            if (stored := _day(pool.timestamp_stored_utc)) is not None:
                row.events.append(_point("pool_stored", stored, details=pool_details, url=pool_url, link="Open pool", key=f"pool_stored|{pool.id}"))
            for d in dilutions.get(pool.id, []):
                if (day := _day(d.timestamp_utc)) is not None:
                    row.events.append(_point("qc", day, f" ({d.identifier})", key=f"qc|{d.id}", url=pool_url, link="Open pool", details=[
                        ("Pool", pool.name), ("Dilution", d.identifier),
                        ("Qubit", f"{d.qubit_concentration:g} ng/µl" if d.qubit_concentration is not None else ""),
                        ("Volume", f"{d.volume_ul:g} µl" if d.volume_ul is not None else ""),
                        ("By", _user(d.first_name, d.last_name)),
                    ]))
            row.events += extras.get(pool.id, [])
            experiment = experiments.get(pool.experiment_id) if pool.experiment_id else None
            last_dilution = dilutions[pool.id][-1] if dilutions.get(pool.id) else None
            molarity = pool.molarity
            row.card = [
                ("Status", pool.status.label),
                ("Type", pool.type.label + (" (made by the customer)" if customer_pool and pool.type != C.PoolType.EXTERNAL else "")),
                ("Request", f"{request.identifier} {request.name}" if request else _listed(sorted(
                    (requests[r].identifier for r in lib_requests if r in requests), reverse=True))),
                ("Requestor", people.get(request.requestor_id, "") if request else ""),
                ("Group", group_names.get(request.group_id, "") if request and request.group_id else ""),
                ("Request assigned", ", ".join(request_assignees.get(request.id, [])) or "nobody yet" if request else ""),
                ("Owner", people.get(pool.owner_id, "")),
                ("Reads requested", _reads(pool.num_m_reads_requested)),
                ("Libraries", f"{len(libs)} ({row.num_prepared} prepared)" if libs and not customer_pool else str(len(libs))),
                ("Lab preps", _listed(sorted({preps[lib.lab_prep_id].name for lib in libs if lib.lab_prep_id in preps}))),
                ("Stored", f"{_short(day)} {day.year}" if (day := stored or pool_times.get((pool.id, C.PoolStatus.STORED.id)))
                 else "date not recorded" if pool.status in (C.PoolStatus.STORED, C.PoolStatus.SEQUENCED, C.PoolStatus.ARCHIVED, C.PoolStatus.REPOOLED) else "not yet"),
                ("Qubit", f"{pool.qubit_concentration:g} ng/µl" if pool.qubit_concentration is not None else ""),
                ("Fragment size", f"{pool.avg_fragment_size} bp" if pool.avg_fragment_size else ""),
                ("Molarity", f"{molarity:.2f} nM" + {"cemm-red": " · out of range", "cemm-yellow": " · borderline"}.get(pool.molarity_color_class, "")
                 if molarity is not None else ""),
                ("QC dilutions", f"{len(dilutions[pool.id])}, the last {last_dilution.identifier} on {_short(_day(last_dilution.timestamp_utc) or self.today)}"
                 if last_dilution else ""),
                ("Experiment", f"{experiment.name} ({experiment.status.label})" if experiment else ""),
                ("Clone of", originals.get(pool.original_pool_id, "") if pool.original_pool_id else ""),
            ]
            row.library_types = _library_types(libs)
            rows.append(row)
        return rows

    def request_events(self, request: models.SeqRequest, times: dict, delivery: dict) -> list[Event]:
        url = str(responses.url_for("seq_request_page", seq_request_id=request.id))
        details = [
            ("Request", f"{request.identifier} {request.name}"), ("Status", request.status.label),
            ("Submission", request.submission_type.label),
        ]
        common = dict(details=details, url=url, link="Open request")
        key = f"r{request.id}"
        events = []
        if (submitted := _day(request.timestamp_submitted_utc)) is not None:
            events.append(_point("submitted", submitted, f" ({request.identifier})", key=f"submitted|{key}", **common))
        if request.sample_submission_event_id and (event := delivery.get(request.sample_submission_event_id)) is not None:
            if (day := _day(event.timestamp_utc)) is not None:
                events.append(_point("delivery_planned", day, f" ({request.identifier})", url=url, link="Open request", key=f"delivery|{key}",
                                     details=details + [("Event", event.title), ("Note", event.note or "")]))
        finished: EventKind = "qc_completed" if request.submission_type == C.SubmissionType.QC_ONLY else "finished"
        for kind, status in (("accepted", C.SeqRequestStatus.ACCEPTED), ("received", C.SeqRequestStatus.SAMPLES_RECEIVED), (finished, C.SeqRequestStatus.FINISHED)):
            if (day := times.get((request.id, status.id))) is not None:
                events.append(_point(kind, day, f" ({request.identifier})", key=f"{kind}|{key}", **common))
        return events

    def request_comments(self, request: models.SeqRequest, notes: dict[int, list[Note]]) -> list[Event]:
        return _comment_events(notes.get(request.id, []), request.identifier, str(responses.url_for("seq_request_page", seq_request_id=request.id)), "Open request")

    def prep_event(self, prep: models.LabPrep | None, times: dict, libs: list, files: dict | None = None, of: str = "this pool") -> Event | None:
        """Started to completed (status history), else (preps from before it) its first to last file upload; up to
        today while preparing."""
        if prep is None:
            return None
        start = times.get((prep.id, None)) or times.get((prep.id, C.PrepStatus.PREPARING.id))
        completed = times.get((prep.id, C.PrepStatus.COMPLETED.id))
        from_files = False
        if start is None and files and prep.id in files:
            start, last = files[prep.id]
            completed = completed or (last if prep.status != C.PrepStatus.PREPARING else None)
            from_files = True
        if start is None:
            start = completed
        if start is None:
            return None
        ongoing = prep.status == C.PrepStatus.PREPARING
        end = self.today if ongoing else (completed or start)
        of_prep = [lib for lib in libs if lib.lab_prep_id == prep.id]
        prepared = sum(1 for lib in of_prep if lib.status in PREPARED)
        return Event(
            "prep", start, max(start, end),
            f"Library prep {prep.name}: {_span(start, end)}{' (under way)' if ongoing else ''}, {prepared} of {len(of_prep)} libraries of {of} prepared",
            done_fraction=prepared / len(of_prep) if of_prep else None, ongoing=ongoing, key=f"prep|{prep.id}",
            url=str(responses.url_for("lab_prep_page", lab_prep_id=prep.id)), link="Open lab prep",
            details=[
                ("Lab prep", prep.name), ("Status", prep.status.label),
                ("Libraries here", f"{prepared} of {len(of_prep)} prepared"),
                ("Started", _short(start)), ("Completed", _short(completed) if completed and not ongoing else "not yet"),
            ] + ([("Dates", "from its file uploads (before the status history)")] if from_files else []),
        )

    def sequencing_event(self, e: models.Experiment, run: models.SeqRun | None, times: dict, about: list[tuple[str, str]], url: str) -> Event | None:
        """The experiment's run: started to completed (the run's own times, else its status changes), or up to today
        while it runs."""
        started = _day(run.get_timestamp("started")) if run else None
        completed = _day(run.get_timestamp("completed")) if run else None
        started = started or times.get((e.id, C.ExperimentStatus.SEQUENCING.id))
        completed = completed or times.get((e.id, C.ExperimentStatus.SEQUENCED.id))
        if started is None:
            return None
        ongoing = completed is None and e.status == C.ExperimentStatus.SEQUENCING
        end = completed or (self.today if ongoing else started)
        return Event(
            "sequencing", started, max(started, end), f"Sequencing {e.name}: {_span(started, end)}{' (running)' if ongoing else ''}",
            ongoing=ongoing, url=url, link="Open experiment", key=f"sequencing|{e.id}", details=about + ([
                ("Instrument", run.instrument_name), ("Flow cell", run.flowcell_id),
                ("Run status", run.status.label), ("Read type", run.read_type.label),
            ] if run else []) + [("Started", _short(started)), ("Completed", _short(completed) if completed else "not yet")],
        )

    def experiment_groups(self, ids: set[int] | None = None) -> list[Group]:
        """Experiments not sequenced yet (Draft, Loaded, Sequencing); sequenced and closed ones are left out (unless
        asked for by ids, whatever their status)."""
        session = self.session
        E = models.Experiment
        experiments = list(session.scalars(sa.select(E).where(E.id.in_(ids) if ids is not None else E.status.in_(OPEN_EXPERIMENT))))
        ids = {e.id for e in experiments}
        times = _status_times(session, "experiment", ids)
        notes = _notes(session, models.Comment, models.Comment.experiment_id, ids)
        extras = self.experiment_extras(experiments)
        runs = {r.experiment_name: r for r in session.scalars(sa.select(models.SeqRun).where(models.SeqRun.experiment_name.in_({e.name for e in experiments})))} if experiments else {}
        pools: dict[int, list[models.Pool]] = defaultdict(list)
        if ids:
            for pool in session.scalars(sa.select(models.Pool).where(models.Pool.experiment_id.in_(ids)).order_by(models.Pool.name)):
                pools[pool.experiment_id].append(pool)
        rows = self.pool_rows([p for ps in pools.values() for p in ps])
        rows_by_id = {r.id: r for r in rows}

        groups = []
        for e in experiments:
            created = _day(e.timestamp_created_utc) or self.today
            url = str(responses.url_for("experiment_page", experiment_id=e.id))
            about = [("Experiment", e.name), ("Workflow", e.workflow.label), ("Status", e.status.label), ("Pools", str(len(pools.get(e.id, []))))]
            events = [_point("created", created, details=about, url=url, link="Open experiment")]
            sequencing = self.sequencing_event(e, runs.get(e.name), times, about, url)
            started = sequencing.start if sequencing else None
            if sequencing is not None:
                events.append(sequencing)
            events += _comment_events(notes.get(e.id, []), e.name, url, "Open experiment") + extras.get(e.id, [])
            group = Group(
                id=f"experiment-{e.id}", title=e.name, url=url,
                sub=f"{e.workflow.label} · {e.status.label}",
                sort=(started or created).isoformat(), run=started, events=events,
                rows=[rows_by_id[f"pool-{p.id}"] for p in pools.get(e.id, []) if f"pool-{p.id}" in rows_by_id],
            )
            group.sub += f" · {_plural(len(group.rows), 'pool')}"
            groups.append(group)
        return groups

    def unpooled_group(self) -> Group:
        """Open pools not on an experiment."""
        pools = list(self.session.scalars(
            sa.select(models.Pool).where(models.Pool.experiment_id.is_(None), models.Pool.status.in_(OPEN_POOL)).order_by(models.Pool.name)
        ))
        rows = self.pool_rows(pools)
        return Group(
            id="unplanned", title="Not on an experiment", url=None, sub=f"{_plural(len(rows), 'open pool')}",
            sort="0000", unplanned=True, rows=rows,
        )

    def add_designs(self, groups: list[Group]) -> list[Group]:
        """Planning board cards (those the board shows: not on completed or archived plans; plan_board): a card of a
        pool in the view adds its expected date (and hold) to that pool's row; a
        card without a pool (only talked about) is a row of its own, under its flow cell's experiment, under its flow
        cell plan, or under "Planned, no flow cell". Returns the groups for the plans."""
        session = self.session
        PD, N = models.PoolDesign, models.TODOComment
        plan_ids = list(session.scalars(plan_board.board_plans_select().with_only_columns(models.FlowCellDesign.id)))
        designs = list(session.scalars(
            plan_board.board_designs_select(plan_ids).options(orm.selectinload(PD.flow_cell_design)).order_by(PD.position.nulls_last(), PD.id)
        ))
        notes = _notes(session, N, N.pool_design_id, {d.id for d in designs})
        board = str(responses.url_for("design"))
        rows_by_pool = {r.id: r for g in groups for r in g.rows}
        experiment_group = {g.id: g for g in groups}
        plan_groups: dict[str, Group] = {}
        for d in designs:
            fcd = d.flow_cell_design
            url = f"{board}#plan-card-{d.id}"
            about = [("Card", d.name), ("Flow cell plan", fcd.name if fcd else "none"),
                     ("Library type", d.library_type.label if d.library_type else ""), ("Samples", str(d.num_samples or "")),
                     ("Reads", _reads(d.num_m_requested_reads))] + ([("On hold", d.hold_reason)] if d.hold_reason else [])
            card_notes = _comment_events(notes.get(d.id, []), d.name, url, "Open on the planning board:")
            expected = (_point("delivery_planned", d.expected_date, " (planning board)", url=url, link="Open the planning board",
                               key=f"expected|design-{d.id}", details=about) if d.expected_date else None)
            if d.pool_id is not None:
                row = rows_by_pool.get(f"pool-{d.pool_id}")
                if row is None:
                    continue
                if expected:
                    row.events.append(expected)
                if d.hold_reason:
                    row.sub = " · ".join([row.sub, "on hold"])
                row.events += card_notes
                continue
            row = Row(
                id=f"design-{d.id}", title=d.name, url=url, pool_type="design",
                sub=" · ".join(filter(None, [
                    "planned", d.library_type.label if d.library_type else None,
                    f"{d.num_samples} samples" if d.num_samples else None, _reads(d.num_m_requested_reads),
                    "on hold" if d.hold_reason else None,
                ])),
                num_libraries=0, num_prepared=0, customer_pool=False,
                events=[_point("board", _day(d.timestamp_created_utc) or self.today, url=url, link="Open the planning board", details=about,
                               key=f"board|{d.id}")] + ([expected] if expected else []) + card_notes,
            )
            if fcd is not None and fcd.experiment_id is not None and f"experiment-{fcd.experiment_id}" in experiment_group:
                experiment_group[f"experiment-{fcd.experiment_id}"].rows.append(row)
                continue
            key = f"plan-{fcd.id}" if fcd is not None else "plan-none"
            if key not in plan_groups:
                plan_groups[key] = Group(
                    id=key, title=f"Planned: {fcd.name}" if fcd is not None else "Planned, no flow cell", url=board,
                    sub="", sort="", unplanned=True,
                )
            plan_groups[key].rows.append(row)
        for g in plan_groups.values():
            g.sub = f"planning board · {_plural(len(g.rows), 'card')}"
        return sorted(plan_groups.values(), key=lambda g: (g.id == "plan-none", g.title))

    def prep_group(self) -> Group:
        """Open raw-samples requests with libraries not in a pool yet: the library prep still to do or under way."""
        session = self.session
        unpooled = session.execute(
            sa.select(models.Library.seq_request_id, models.Library.status, models.Library.lab_prep_id)
            .join(models.SeqRequest, models.SeqRequest.id == models.Library.seq_request_id)
            .where(models.Library.pool_id.is_(None), models.SeqRequest.status.in_(OPEN_REQUEST))
            .where(models.SeqRequest.submission_type == C.SubmissionType.RAW_SAMPLES)
            .where(models.Library.status.not_in((C.LibraryStatus.FAILED, C.LibraryStatus.REJECTED, C.LibraryStatus.REMOVED)))
        ).all()
        by_request: dict[int, list] = defaultdict(list)
        for lib in unpooled:
            by_request[lib.seq_request_id].append(lib)
        rows = []
        if by_request:
            requests = list(session.scalars(sa.select(models.SeqRequest).where(models.SeqRequest.id.in_(set(by_request))).order_by(models.SeqRequest.id)))
            times = _status_times(session, "seq_request", set(by_request))
            notes = _notes(session, models.Comment, models.Comment.seq_request_id, set(by_request))
            extras = self.request_extras(requests)
            delivery = {e.id: e for e in session.scalars(sa.select(models.Event).where(models.Event.id.in_(
                {r.sample_submission_event_id for r in requests if r.sample_submission_event_id})))}
            prep_ids = {lib.lab_prep_id for lib in unpooled if lib.lab_prep_id}
            preps = {p.id: p for p in session.scalars(sa.select(models.LabPrep).where(models.LabPrep.id.in_(prep_ids)))} if prep_ids else {}
            prep_times = _status_times(session, "lab_prep", prep_ids)
            for request in requests:
                libs = by_request[request.id]
                row = Row(
                    id=f"request-{request.id}", title=f"{request.identifier} {request.name}"[:80],
                    url=str(responses.url_for("seq_request_page", seq_request_id=request.id)),
                    sub=f"{_plural(len(libs), 'library')} not in a pool", status=_status_badge(request.status),
                    num_libraries=len(libs), num_prepared=sum(1 for lib in libs if lib.status in PREPARED), customer_pool=False,
                    events=self.request_events(request, times, delivery) + self.request_comments(request, notes) + extras.get(request.id, []),
                )
                for prep_id in sorted({lib.lab_prep_id for lib in libs if lib.lab_prep_id}):
                    if (event := self.prep_event(preps.get(prep_id), prep_times, libs)) is not None:
                        row.events.append(event)
                rows.append(row)
        return Group(
            id="prep", title="Library prep", url=None, sub=f"{len(rows)} raw-samples {'request' if len(rows) == 1 else 'requests'}",
            sort="0000", headless=True, rows=rows,
        )

    def prep_rows(self, preps: list[models.LabPrep], a: dt.date | None = None, b: dt.date | None = None) -> list[tuple[C.LabChecklistType, Row]]:
        """A row per prep (with its prep type): the prep, the QC dilutions of the pools made from it, the sequencing
        of its libraries. With a and b, only those preparing or with events between them."""
        session = self.session
        L, P, D, U = models.Library, models.Pool, models.PoolDilution, models.User
        prep_ids = {p.id for p in preps}
        if not prep_ids:
            return []
        libs_of: dict[int, list] = defaultdict(list)
        for lib in session.execute(
            sa.select(L.lab_prep_id, L.status, L.experiment_id).where(L.lab_prep_id.in_(prep_ids))
            .where(L.status.not_in((C.LibraryStatus.FAILED, C.LibraryStatus.REJECTED, C.LibraryStatus.REMOVED)))
        ):
            libs_of[lib.lab_prep_id].append(lib)
        times = _status_times(session, "lab_prep", prep_ids)
        notes = _notes(session, models.Comment, models.Comment.lab_prep_id, prep_ids)
        extras = self.prep_extras(preps)
        # its first and last file upload (before the status history, the prep's dates): its own files and the
        # Bioanalyzer reports of its libraries and pools
        MF = models.MediaFile
        uploads = sa.union_all(
            sa.select(MF.lab_prep_id.label("prep_id"), MF.timestamp_utc).where(MF.lab_prep_id.in_(prep_ids)),
            sa.select(L.lab_prep_id, MF.timestamp_utc).join(MF, MF.id == L.ba_report_id).where(L.lab_prep_id.in_(prep_ids)),
            sa.select(P.lab_prep_id, MF.timestamp_utc).join(MF, MF.id == P.ba_report_id).where(P.lab_prep_id.in_(prep_ids)),
        ).subquery()
        files = {prep_id: (_day(first), _day(last)) for prep_id, first, last in session.execute(
            sa.select(uploads.c.prep_id, sa.func.min(uploads.c.timestamp_utc), sa.func.max(uploads.c.timestamp_utc)).group_by(uploads.c.prep_id)
        )}
        pools = {pool.id: pool for pool in session.execute(sa.select(P.id, P.name, P.lab_prep_id).where(P.lab_prep_id.in_(prep_ids)))}
        dilutions: dict[int, list] = defaultdict(list)
        if pools:
            for d in session.execute(
                sa.select(D.id, D.pool_id, D.identifier, D.timestamp_utc, D.qubit_concentration, U.first_name, U.last_name)
                .outerjoin(U, U.id == D.operator_id).where(D.pool_id.in_(set(pools))).order_by(D.timestamp_utc)
            ):
                dilutions[pools[d.pool_id].lab_prep_id].append(d)
        experiment_ids = {lib.experiment_id for libs in libs_of.values() for lib in libs if lib.experiment_id}
        experiments = {e.id: e for e in session.scalars(sa.select(models.Experiment).where(models.Experiment.id.in_(experiment_ids)))} if experiment_ids else {}
        experiment_times = _status_times(session, "experiment", experiment_ids)
        runs = {r.experiment_name: r for r in session.scalars(sa.select(models.SeqRun).where(models.SeqRun.experiment_name.in_({e.name for e in experiments.values()})))} if experiments else {}
        pooled = _pooled(session, L.lab_prep_id, prep_ids)

        rows: list[tuple[C.LabChecklistType, Row]] = []
        for prep in preps:
            libs = libs_of.get(prep.id, [])
            url = str(responses.url_for("lab_prep_page", lab_prep_id=prep.id))
            events: list[Event] = []
            if (event := self.prep_event(prep, times, libs, files, of="this prep")) is not None:
                events.append(event)
                # its ends as steps of their own: started, and completed unless still preparing
                about = [("Lab prep", prep.name)] + [d for d in event.details if d[0] in ("Libraries here", "Dates")]
                events.append(_point("prep_started", event.start, f" ({prep.name})", key=f"prep_started|{prep.id}", url=url, link="Open lab prep", details=about))
                if not event.ongoing and event.end is not None:
                    events.append(_point("prep_completed", event.end, f" ({prep.name})", key=f"prep_completed|{prep.id}", url=url, link="Open lab prep", details=about))
            events += _pooled_events(pooled, prep.id, prep.name, url, "Open lab prep", [("Lab prep", prep.name)])
            events += _comment_events(notes.get(prep.id, []), prep.name, url, "Open lab prep") + extras.get(prep.id, [])
            for d in dilutions.get(prep.id, []):
                if (day := _day(d.timestamp_utc)) is not None:
                    pool = pools[d.pool_id]
                    events.append(_point("qc", day, f" ({pool.name}, {d.identifier})", key=f"qc|{d.id}", url=str(responses.url_for("pool_page", pool_id=pool.id)), link="Open pool", details=[
                        ("Pool", pool.name), ("Dilution", d.identifier),
                        ("Qubit", f"{d.qubit_concentration:g} ng/µl" if d.qubit_concentration is not None else ""),
                        ("By", _user(d.first_name, d.last_name)),
                    ]))
            for experiment_id in sorted({lib.experiment_id for lib in libs if lib.experiment_id}):
                if (e := experiments.get(experiment_id)) is not None:
                    n = sum(1 for lib in libs if lib.experiment_id == e.id)
                    about = [("Experiment", e.name), ("Workflow", e.workflow.label), ("Status", e.status.label), ("Libraries of this prep", str(n))]
                    if (sequencing := self.sequencing_event(e, runs.get(e.name), experiment_times, about, str(responses.url_for("experiment_page", experiment_id=e.id)))) is not None:
                        events.append(sequencing)
            preparing = prep.status == C.PrepStatus.PREPARING
            if a is not None and b is not None and not preparing and not any(e.start <= b and (e.end or e.start) >= a for e in events):
                continue
            periods = self.prep_periods(prep, events)
            changed = [day for (prep_id, _), day in times.items() if prep_id == prep.id]
            activity = max(filter(None, [*changed, files[prep.id][1] if prep.id in files else None]), default=None)
            prepared = sum(1 for lib in libs if lib.status in PREPARED)
            rows.append((prep.checklist_type, Row(
                id=f"prep-{prep.id}", title=prep.name, url=url,
                sub=prep.service_type.label, status=_status_badge(prep.status),
                num_libraries=len(libs), num_prepared=prepared, customer_pool=False, events=events, activity=activity, periods=periods,
                # preparing first, then the latest activity first
                sort=("1|" if preparing else "0|") + max(((e.end or e.start) for e in events), default=self.today).isoformat(),
            )))
        return rows

    def prep_groups(self) -> list[Group]:
        """Lab preps still preparing, by prep type, QC preps (any checklist) in a group of their own (those idle for
        STALE_DAYS in a Stale group), then the closed ones (completed, archived) in one group of their own, folded,
        the latest finished first."""
        by_type: dict[C.LabChecklistType | None, list[Row]] = defaultdict(list)   # None: QC preps
        closed: list[Row] = []
        preps = list(self.session.scalars(sa.select(models.LabPrep).order_by(models.LabPrep.id)))
        qc = {f"prep-{prep.id}" for prep in preps if prep.is_qc}
        for checklist_type, row in self.prep_rows(preps):
            if row.sort.startswith("1|"):
                by_type[None if row.id in qc else checklist_type].append(row)
            else:
                if row.id not in qc:   # a QC prep's sub already says Quality Control
                    row.sub = f"{checklist_type.label} · {row.sub}"   # not under its type's group
                # the latest finished first: the end of its prep bar (marked completed)
                done = max(((e.end or e.start) for e in row.events if e.kind == "prep"), default=None)
                row.sort = f"0|{done.isoformat() if done else ''}"
                closed.append(row)
        groups = []
        stale: list[Row] = []
        for checklist_type in sorted(by_type, key=lambda t: (t is None, t.id if t is not None else 0)):
            preparing, stale_here = _split_stale(by_type[checklist_type], self.today)
            stale += stale_here
            if not preparing:
                continue
            rows = sorted(preparing, key=lambda r: r.sort, reverse=True)
            groups.append(Group(
                id=f"prep-type-{checklist_type.id}" if checklist_type is not None else "prep-qc",
                title=checklist_type.label if checklist_type is not None else C.ServiceType.QC.label, url=None, noun="prep",
                sub=f"{_plural(len(rows), 'prep')} · {_plural(sum(r.num_libraries for r in rows), 'library')}", sort="", rows=rows,
            ))
        if stale:
            groups.append(_stale_group("preps", sorted(stale, key=lambda r: r.sort, reverse=True), "prep"))
        if closed:
            groups.append(Group(
                id="preps-closed", title="Completed", url=None, noun="prep", folded=True,
                sub=f"{_plural(len(closed), 'prep')} · all prep types, the latest finished first", sort="",
                rows=sorted(closed, key=lambda r: r.sort, reverse=True),
            ))
        return groups

    def prep_periods(self, prep: models.LabPrep, events: list[Event]) -> list[Period]:
        """A prep is open from its start until it is marked completed (its prep bar's span); up to today while
        preparing."""
        prep_event = next((e for e in events if e.kind == "prep"), None)
        if prep_event is None:
            return []
        start, end = prep_event.start, prep_event.end or prep_event.start
        if prep.status == C.PrepStatus.PREPARING:
            return [Period(start, max(start, self.today), True, "Prep started", by="prep_started")]
        from_files = any(label == "Dates" for label, _ in prep_event.details)
        return [Period(start, max(start, end), False, "Prep started", "Marked completed" + (" (date from its last file upload)" if from_files else ""), by="prep_started")]

    def project_groups(self) -> list[Group]:
        """Open projects (Processing, Sequenced) in three groups:
        - Sequenced: status Sequenced, sequenced within STALE_DAYS (its latest sequencing event: the change to
          Sequenced or a run completed), the most recently sequenced first: data to process and release;
        - Open, not sequenced yet: Processing, with activity within STALE_DAYS, the latest activity first;
        - Stale (folded): those Sequenced longer ago (or since a date not recorded) without their data released, and
          those Processing with no activity for as long, the most recently sequenced first."""
        projects = list(self.session.scalars(sa.select(models.Project).where(models.Project.status.in_(OPEN_PROJECT))))
        status = {f"project-{p.id}": p.status for p in projects}
        sequenced_rows, open_rows, stale = [], [], []
        for row in self.project_rows(projects):
            sequenced = _last_sequenced(row.events)
            last = _last_activity(row, self.today)
            row.sort = f"1|{sequenced.isoformat()}" if sequenced else f"0|{last or ''}"
            if status[row.id] != C.ProjectStatus.SEQUENCED:
                still, _ = _split_stale([row], self.today)
                if still:
                    row.sort = (last or self.today).isoformat()
                    open_rows.append(row)
                else:
                    stale.append(row)
            elif sequenced is not None and (self.today - sequenced).days < STALE_DAYS:
                sequenced_rows.append(row)
            else:
                row.sub = " · ".join([row.sub, f"sequenced {_short(sequenced)} {sequenced.year}" if sequenced else "sequenced, date not recorded"])
                stale.append(row)
        groups = []
        for id_, title, sub, rows in (
            ("projects-sequenced", "Sequenced", "data to process and release, the most recently sequenced first", sequenced_rows),
            ("projects-open", "Open, not sequenced yet", "the latest activity first", open_rows),
        ):
            if rows:
                groups.append(Group(id=id_, title=title, url=None, sub=f"{_plural(len(rows), 'project')} · {sub}", sort="",
                                    rows=sorted(rows, key=lambda r: r.sort, reverse=True)))
        if stale:
            groups.append(_stale_group(
                "projects", sorted(stale, key=lambda r: r.sort, reverse=True), "project",
                title=f"Stale: sequenced {STALE_DAYS}+ days ago or idle, data not released", clear="release (Delivered) or archive them to clear this list",
            ))
        return groups

    def project_rows(self, projects: list[models.Project], a: dt.date | None = None, b: dt.date | None = None) -> list[Row]:
        """A row per project: project created, its requests' events, a sequencing bar per experiment with its
        libraries, project sequenced, data released (status Delivered). With a and b, only those with events
        between them."""
        session = self.session
        S, SL, L = models.Sample, models.links.SampleLibraryLink, models.Library
        ids = {p.id for p in projects}
        links = session.execute(
            sa.select(S.project_id, L.seq_request_id, L.experiment_id).distinct()
            .join(SL, SL.sample_id == S.id).join(L, L.id == SL.library_id)
            .where(S.project_id.in_(ids))
        ).all() if ids else []
        request_ids: dict[int, set[int]] = defaultdict(set)
        experiment_ids: dict[int, set[int]] = defaultdict(set)
        for project_id, request_id, experiment_id in links:
            request_ids[project_id].add(request_id)
            if experiment_id is not None:
                experiment_ids[project_id].add(experiment_id)
        all_requests = set().union(*request_ids.values()) if request_ids else set()
        all_experiments = set().union(*experiment_ids.values()) if experiment_ids else set()
        requests = {r.id: r for r in session.scalars(sa.select(models.SeqRequest).where(models.SeqRequest.id.in_(all_requests)))} if all_requests else {}
        request_times = _status_times(session, "seq_request", all_requests)
        request_notes = _notes(session, models.Comment, models.Comment.seq_request_id, all_requests)
        delivery = {e.id: e for e in session.scalars(sa.select(models.Event).where(models.Event.id.in_(
            {r.sample_submission_event_id for r in requests.values() if r.sample_submission_event_id})))} if requests else {}
        experiments = {e.id: e for e in session.scalars(sa.select(models.Experiment).where(models.Experiment.id.in_(all_experiments)))} if all_experiments else {}
        experiment_times = _status_times(session, "experiment", all_experiments)
        runs = {r.experiment_name: r for r in session.scalars(sa.select(models.SeqRun).where(models.SeqRun.experiment_name.in_({e.name for e in experiments.values()})))} if experiments else {}
        project_history = _status_history(session, "project", ids, baseline=True)
        request_history = _status_history(session, "seq_request", all_requests)
        # for the name's hover card and the assignees
        U, PAL = models.User, models.links.ProjectAssigneeLink
        people = {u.id: u for u in session.scalars(sa.select(U).where(U.id.in_({p.owner_id for p in projects})))} if projects else {}
        group_names = dict(session.execute(sa.select(models.Group.id, models.Group.name).where(
            models.Group.id.in_({p.group_id for p in projects if p.group_id}))).all()) if any(p.group_id for p in projects) else {}
        assignees: dict[int, list[dict]] = defaultdict(list)
        for project_id, user_id, first, last in session.execute(
            sa.select(PAL.project_id, U.id, U.first_name, U.last_name).join(U, U.id == PAL.user_id)
            .where(PAL.project_id.in_(ids)).order_by(U.first_name, U.last_name)
        ) if ids else []:
            assignees[project_id].append({"id": user_id, "name": f"{first} {last}", "initials": first[:1] + last[:1]})
        num_samples = dict(session.execute(sa.select(S.project_id, sa.func.count(S.id)).where(S.project_id.in_(ids)).group_by(S.project_id)).all()) if ids else {}
        libraries: dict[int, list] = defaultdict(list)
        for lib in session.execute(
            sa.select(S.project_id, L.id, L.type, L.mux_type, L.status).distinct()
            .join(SL, SL.sample_id == S.id).join(L, L.id == SL.library_id).where(S.project_id.in_(ids))
        ) if ids else []:
            libraries[lib.project_id].append(lib)
        ST = models.ShareToken
        tokens = {t.uuid: t for t in session.scalars(
            sa.select(ST).where(ST.uuid.in_({p.share_token_uuid for p in projects if p.share_token_uuid}))
            .options(orm.with_expression(ST._num_paths, ST.num_paths.expression))
        )} if any(p.share_token_uuid for p in projects) else {}

        rows = []
        for project in projects:
            url = str(responses.url_for("project_page", project_id=project.id))
            name = " ".join(filter(None, [project.identifier, project.title]))
            n_requests, n_experiments = len(request_ids.get(project.id, ())), len(experiment_ids.get(project.id, ()))
            about = [("Project", name), ("Status", project.status.label),
                     ("Requests", str(n_requests)), ("Experiments", str(n_experiments))]
            events: list[Event] = []
            if (created := _day(project.timestamp_created_utc)) is not None:
                events.append(_point("project_created", created, details=about, url=url, link="Open project"))
            for request_id in sorted(request_ids.get(project.id, ())):
                if (request := requests.get(request_id)) is not None:
                    events += [e for e in self.request_events(request, request_times, delivery) if e.kind != "delivery_planned" or e.start >= self.today]
                    events += self.request_comments(request, request_notes)
            for experiment_id in sorted(experiment_ids.get(project.id, ())):
                if (e := experiments.get(experiment_id)) is not None:
                    e_url = str(responses.url_for("experiment_page", experiment_id=e.id))
                    e_about = [("Experiment", e.name), ("Workflow", e.workflow.label), ("Status", e.status.label)]
                    if (sequencing := self.sequencing_event(e, runs.get(e.name), experiment_times, e_about, e_url)) is not None:
                        events.append(sequencing)
            # each change to Sequenced and to Delivered (released); the share link's creation is a release too (status
            # history only goes back to 2026-10-17; the link is the latest one)
            history = [(f, t, ts) for f, t, ts in project_history.get(project.id, []) if f is not None]
            released: dict[dt.date, list[tuple[str, str]]] = {}
            for _, to_status, ts in history:
                if (day := _day(ts)) is None:
                    continue
                if to_status == C.ProjectStatus.SEQUENCED.id:
                    events.append(_point("project_sequenced", day, details=about, url=url, link="Open project", key=f"project_sequenced|{day}"))
                elif to_status == C.ProjectStatus.DELIVERED.id:
                    released[day] = []
            token = tokens.get(project.share_token_uuid) if project.share_token_uuid else None
            if token is not None and (day := _day(token.created_utc)) is not None:
                released[day] = [("Shared paths", str(token.num_paths)), ("Link valid until", _short(localize(token.expiration).date()) + (" (expired)" if token.is_expired else ""))]
            for day, share in sorted(released.items()):
                events.append(_point("released", day, details=about + share, url=url, link="Open project", key=f"released|{day}"))

            # open stretches: a request accepted (or, before the status history, one that got past acceptance:
            # from its submission) or the project set back to Processing opens it; a release, Delivered or
            # Archived closes it
            marks: list[Mark] = []
            for request_id in request_ids.get(project.id, ()):
                if (request := requests.get(request_id)) is None:
                    continue
                accepted = [ts for f, t, ts in request_history.get(request_id, []) if f is not None and t == C.SeqRequestStatus.ACCEPTED.id]
                marks += [(ts, True, f"Request {request.identifier} accepted", False) for ts in accepted]
                if not accepted and request.status in PAST_ACCEPTED and request.timestamp_submitted_utc is not None:
                    marks.append((request.timestamp_submitted_utc, True, f"Request {request.identifier} submitted", False))
            for from_status, to_status, ts in project_history.get(project.id, []):
                if from_status is None:
                    # created, or the status found when the history began: closed by then if Delivered or Archived
                    if to_status in (C.ProjectStatus.DELIVERED.id, C.ProjectStatus.ARCHIVED.id):
                        marks.append((ts, False, "Data released (before the status history)", True))
                elif to_status == C.ProjectStatus.PROCESSING.id and from_status != C.ProjectStatus.SEQUENCED.id:
                    marks.append((ts, True, "Project reopened" if from_status == C.ProjectStatus.DELIVERED.id else "Project set to Processing", False))
                elif to_status == C.ProjectStatus.DELIVERED.id:
                    marks.append((ts, False, "Data released", False))
                elif to_status == C.ProjectStatus.ARCHIVED.id:
                    marks.append((ts, False, "Archived", False))
            # a share link closes the project unless it is still open (data shared while it is still worked on)
            if token is not None and project.status not in OPEN_PROJECT:
                marks.append((token.created_utc, False, "Data released (share link)", False))
            event_days = [d for e in events if e.kind not in NOTE_KINDS for d in (e.start, e.end) if d is not None]
            periods = _periods(marks, project.status in OPEN_PROJECT, self.today, event_days)
            if a is not None and b is not None and not any(e.start <= b and (e.end or e.start) >= a for e in events):
                continue
            libs = libraries.get(project.id, [])
            owner = people.get(project.owner_id)
            sequenced = _last_sequenced(events)
            released_days = [e.start for e in events if e.kind == "released"]
            card = [
                ("Status", project.status.label),
                ("Owner", owner.name if owner else ""),
                ("Group", group_names.get(project.group_id, "") if project.group_id else ""),
                ("Created", f"{_short(created)} {created.year}" if created else ""),
                ("First opened", f"{_short(periods[0].start)} {periods[0].start.year} · {periods[0].opened}" if periods else "not yet"),
                ("Last opened", f"{_short(periods[-1].start)} {periods[-1].start.year} · {periods[-1].opened}" if len(periods) > 1 else ""),
                ("Last sequenced", f"{_short(sequenced)} {sequenced.year}" if sequenced else "not yet"),
                ("Data released", f"{_short(max(released_days))} {max(released_days).year}" if released_days else ""),
                ("Samples", str(num_samples.get(project.id, 0))),
                ("Libraries", f"{len(libs)} ({sum(1 for lib in libs if lib.status in PREPARED)} prepared)" if libs else "0"),
                ("Requests", _listed(sorted((requests[r].identifier for r in request_ids.get(project.id, ()) if r in requests), reverse=True))),
                ("Experiments", _listed(sorted((experiments[e].name for e in experiment_ids.get(project.id, ()) if e in experiments), reverse=True))),
                ("Description", _clip(project.description or "", 140)),
            ]
            rows.append(Row(
                id=f"project-{project.id}", title=name, url=url,
                sub=f"{_plural(n_requests, 'request')} · {_plural(n_experiments, 'experiment')}", status=_status_badge(project.status),
                num_libraries=0, num_prepared=0, customer_pool=False, events=events, periods=periods,
                sort=max((e.end or e.start) for e in events).isoformat() if events else "",
                identifier=project.identifier, card=card, assignees=assignees.get(project.id, []), library_types=_library_types(libs),
                assign_url=str(responses.url_for("add_project_assignee", project_id=project.id)) if self.user_id is not None else None,
                unassign_url=str(responses.url_for("remove_project_assignee", project_id=project.id, assignee_id=self.user_id)) if self.user_id is not None else None,
            ))
        return rows


    def experiment_sequencing(self, ids: set[int]) -> dict[int, Event]:
        """The sequencing of each of these experiments that started."""
        if not ids:
            return {}
        experiments = list(self.session.scalars(sa.select(models.Experiment).where(models.Experiment.id.in_(ids))))
        times = _status_times(self.session, "experiment", ids)
        runs = {r.experiment_name: r for r in self.session.scalars(sa.select(models.SeqRun).where(models.SeqRun.experiment_name.in_({e.name for e in experiments})))}
        sequencing = {}
        for e in experiments:
            about = [("Experiment", e.name), ("Workflow", e.workflow.label), ("Status", e.status.label)]
            if (event := self.sequencing_event(e, runs.get(e.name), times, about, str(responses.url_for("experiment_page", experiment_id=e.id)))) is not None:
                sequencing[e.id] = event
        return sequencing

    def show_rows(self, kind: ShowKind, ids: set[int]) -> list[Row]:
        """A row per record of one kind, whatever its status and however old, with all its events and open stretches
        (the views leave out what is closed or stale; this does not)."""
        session = self.session
        if kind == "project":
            return self.project_rows(list(session.scalars(sa.select(models.Project).where(models.Project.id.in_(ids)))))
        if kind == "prep":
            return [row for _, row in self.prep_rows(list(session.scalars(sa.select(models.LabPrep).where(models.LabPrep.id.in_(ids)))))]
        if kind == "pool":
            pools = list(session.scalars(sa.select(models.Pool).where(models.Pool.id.in_(ids))))
            rows = self.pool_rows(pools, drafts=True)
            self.add_designs([Group(id="show", title="", url=None, sub="", sort="", rows=rows)])
            sequencing = self.experiment_sequencing({p.experiment_id for p in pools if p.experiment_id})
            of = {f"pool-{p.id}": p for p in pools}
            for row in rows:
                pool = of[row.id]
                run = sequencing.get(pool.experiment_id) if pool.experiment_id else None
                if run is not None:
                    row.events.append(run)
                row.periods = _open_until(
                    row.events, ("accepted", "submitted", "board", "prep", "pool_stored", "qc"), pool.status in OPEN_POOL,
                    (run.end or run.start, "Sequenced") if run is not None and not run.ongoing else None, self.today,
                )
            return rows
        if kind == "experiment":
            groups = self.experiment_groups(ids)
            self.add_designs(groups)
            experiments = {e.id: e for e in session.scalars(sa.select(models.Experiment).where(models.Experiment.id.in_(ids)))}
            rows = []
            for g in groups:
                # one row: the experiment's own events and those of its pools (and of cards planned on it)
                events = {e.key or f"{e.kind}|{e.start}": e for e in g.events + [e for r in g.rows for e in r.events]}
                run = next((e for e in g.events if e.kind == "sequencing"), None)
                e = experiments[int(g.id.removeprefix("experiment-"))]
                rows.append(Row(
                    id=g.id, title=g.title, url=g.url or "", sub=g.sub, num_libraries=0, num_prepared=0, customer_pool=False,
                    events=list(events.values()), periods=_open_until(
                        g.events, ("created",), e.status in OPEN_EXPERIMENT,
                        (run.end or run.start, "Sequenced") if run is not None and not run.ongoing else None, self.today,
                    ),
                ))
            return rows
        # a request: its events, its libraries' preps and sequencing
        L = models.Library
        requests = list(session.scalars(sa.select(models.SeqRequest).where(models.SeqRequest.id.in_(ids))))
        times = _status_times(session, "seq_request", ids)
        notes = _notes(session, models.Comment, models.Comment.seq_request_id, ids)
        extras = self.request_extras(requests)
        delivery = {e.id: e for e in session.scalars(sa.select(models.Event).where(models.Event.id.in_(
            {r.sample_submission_event_id for r in requests if r.sample_submission_event_id})))}
        libs = session.execute(
            sa.select(L.seq_request_id, L.status, L.lab_prep_id, L.experiment_id).where(L.seq_request_id.in_(ids))
            .where(L.status.not_in((C.LibraryStatus.FAILED, C.LibraryStatus.REJECTED, C.LibraryStatus.REMOVED)))
        ).all()
        prep_ids = {lib.lab_prep_id for lib in libs if lib.lab_prep_id}
        preps = {p.id: p for p in session.scalars(sa.select(models.LabPrep).where(models.LabPrep.id.in_(prep_ids)))} if prep_ids else {}
        prep_times = _status_times(session, "lab_prep", prep_ids)
        sequencing = self.experiment_sequencing({lib.experiment_id for lib in libs if lib.experiment_id})
        rows = []
        for request in requests:
            mine = [lib for lib in libs if lib.seq_request_id == request.id]
            events = self.request_events(request, times, delivery) + self.request_comments(request, notes) + extras.get(request.id, [])
            for prep_id in sorted({lib.lab_prep_id for lib in mine if lib.lab_prep_id}):
                if (event := self.prep_event(preps.get(prep_id), prep_times, mine, of="this request")) is not None:
                    events.append(event)
            events += [sequencing[i] for i in sorted({lib.experiment_id for lib in mine if lib.experiment_id}) if i in sequencing]
            finished = times.get((request.id, C.SeqRequestStatus.FINISHED.id))
            rows.append(Row(
                id=f"request-{request.id}", title=f"{request.identifier} {request.name}"[:80],
                url=str(responses.url_for("seq_request_page", seq_request_id=request.id)),
                sub=f"{request.status.label} · {request.submission_type.label} · {_plural(len(mine), 'library')}",
                num_libraries=len(mine), num_prepared=sum(1 for lib in mine if lib.status in PREPARED), customer_pool=False, events=events,
                periods=_open_until(
                    events, ("accepted", "submitted"), request.status in OPEN_REQUEST + (C.SeqRequestStatus.DATA_PROCESSING,),
                    (finished, "Request finished") if finished else None, self.today,
                ),
            ))
        return rows


def show(session: Any, refs: list[tuple[ShowKind, int]], today: dt.date | None = None, user_id: int | None = None) -> dict:
    """Chosen records, one row each in the order asked, with all their events whatever their dates, status or
    staleness: for "show in timeline" on a record's page (and, later, search results). Like a view's answer, plus
    a label (what kind), the title and the days its rows span (null: no events)."""
    today = today or dt.date.today()
    loader = _Loader(session, today, user_id)
    by_kind: dict[ShowKind, set[int]] = defaultdict(set)
    for kind, id in refs:
        by_kind[kind].add(id)
    found = {row.id: row for kind, ids in by_kind.items() for row in loader.show_rows(kind, ids)}
    rows = [found[f"{kind}-{id}"] for kind, id in dict.fromkeys(refs) if f"{kind}-{id}" in found]
    label = SHOW_KINDS[refs[0][0]] if len(refs) == 1 and rows else _plural(len(rows), "record")
    title = f"{label} {rows[0].title}" if len(refs) == 1 and rows else label
    group = Group(id="show", title=title, url=None, sub="", sort="0000", headless=True, rows=rows)
    days = [d for r in rows for e in r.events for d in (e.start, e.end or e.start)] + [d for r in rows for p in r.periods for d in (p.start, p.end)]
    return {
        "view": "show", "ranged": False, "label": label, "title": title, "span": [min(days).isoformat(), max(days).isoformat()] if days else None,
        "today": today.isoformat(), "groups": [group.as_json(today)],
    }

def load(session: Any, a: dt.date, b: dt.date, view: View = "pools", today: dt.date | None = None, user_id: int | None = None) -> dict:
    """The groups of one view (see the module docstring) with their events; the calendar orders them by "sort".
    user_id: the user asking, for the (un)assign URLs of project rows."""
    today = today or dt.date.today()
    loader = _Loader(session, today, user_id)
    if view == "pools":
        groups = [loader.unpooled_group()] + sorted(loader.experiment_groups(), key=lambda g: g.sort)
        groups += loader.add_designs(groups)
        # pools not on an experiment and cards without a pool can go stale; those on an experiment are planned work
        stale: list[Row] = []
        for group in groups:
            if not group.id.startswith("experiment-"):
                group.rows, stale_here = _split_stale(group.rows, today)
                stale += stale_here
        groups = [g for g in groups if g.rows or g.id.startswith("experiment-") or g.id == "unplanned"]
        if stale:
            groups.append(_stale_group("pools", stale, "pool"))
    elif view == "samples":
        groups = [loader.prep_group()]
        groups[0].rows, stale = _split_stale(groups[0].rows, today)
        if stale:
            groups.append(_stale_group("samples", stale, "raw-samples request"))
    elif view == "preps":
        groups = loader.prep_groups()
    else:
        groups = loader.project_groups()
    for n, group in enumerate(groups):
        group.sort = f"{n:04d}"
        if view in ("pools", "samples"):
            # open work, open since its first acceptance (or submission) or, for an experiment, its creation
            group.periods = _open_since(group.events, ("created",), today)
            for row in group.rows:
                row.periods = _open_since(row.events, ("accepted", "submitted", "board"), today)
                if row.card is not None and row.periods:
                    row.card.insert(1, ("Open since", f"{_short(row.periods[0].start)} {row.periods[0].start.year} · {row.periods[0].opened}"))
    return {
        "view": view, "ranged": False, "start": a.isoformat(), "end": b.isoformat(), "today": today.isoformat(),
        "groups": [g.as_json(today) for g in groups],
    }
