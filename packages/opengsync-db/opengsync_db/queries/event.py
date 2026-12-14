from datetime import datetime
import sqlalchemy as sa
from sqlalchemy import sql

from ..models import Event
from ..categories import EventType


def create(
    title: str, timestamp_utc: datetime, type: EventType,
    user_id: int, note: str | None = None
) -> Event:
    # titles embed user-chosen names (e.g. a 128-char seq request name): clip to the column instead of failing the insert
    max_length = Event.__table__.c.title.type.length
    event = Event(
        title=title.strip()[:max_length].rstrip(),
        timestamp_utc=timestamp_utc,
        type=type,
        note=note,
        creator_id=user_id,
    )
    return event


def select(
    id: int | None = None,
    type: EventType | None = None,
    type_in: list[EventType] | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    statement: sql.Select[Event] = sa.select(Event),
) -> sql.Select[Event]:
    if id is not None:
        statement = statement.where(Event.id == id)
    if type is not None:
        statement = statement.where(Event.type == type)
    if type_in is not None:
        statement = statement.where(Event.type.in_(type_in))
    if start_date is not None:
        statement = statement.where(Event.timestamp_utc >= start_date)
    if end_date is not None:
        statement = statement.where(Event.timestamp_utc <= end_date)

    return statement