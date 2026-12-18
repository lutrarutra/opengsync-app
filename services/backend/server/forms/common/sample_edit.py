"""Who may edit a sample's name, organism and project, and what a rename does to its libraries.

A sample with a sequenced library is admin-only (Q.sample.edit_access_level). Renaming a sample also
renames the libraries named after it: ``library.sample_name`` follows, and ``library.name`` is derived
from it (see docs/library-names.md). Multiplexed libraries carry their pool's name and are not touched.
"""
from typing import Sequence

import sqlalchemy as sa

from opengsync_db import SyncSession, models, queries as Q, categories as C

SEQUENCED_ADMIN_ONLY = (
    "Only admins can edit samples with sequenced libraries (their data was delivered under the current name):"
)
NOT_DRAFT = "You can only edit samples of your draft projects (contact us to change submitted samples):"
SAMPLE_LOCKED = "This sample has sequenced libraries: only admins can change its name or organism."


def editable(user_id: int) -> sa.ColumnElement[bool]:
    """WHERE clause: the user may edit the sample's name, organism and project."""
    return Q.sample.edit_access_level(user_id) >= C.AccessLevel.WRITE


def count_editable(session: SyncSession, user_id: int, seq_request_id: int) -> int:
    """How many samples of the request the user may edit."""
    return session.scalar(
        sa.select(sa.func.count()).select_from(
            Q.sample.select(seq_request_id=seq_request_id).where(editable(user_id)).subquery()
        )
    ) or 0


def not_editable(session: SyncSession, user_id: int, sample_ids: Sequence[int]) -> list[str]:
    """Names of the samples the user may not edit, e.g. ones with sequenced libraries for non-admins."""
    if not sample_ids:
        return []
    return list(session.scalars(
        sa.select(models.Sample.name)
        .where(models.Sample.id.in_(sample_ids), sa.not_(editable(user_id)))
        .order_by(models.Sample.name)
    ))


def not_editable_reason(user: models.User) -> str:
    """Why ``not_editable`` lists samples: for insiders only sequenced libraries lock a sample."""
    return SEQUENCED_ADMIN_ONLY if user.is_insider else NOT_DRAFT


def libraries_named_after(session: SyncSession, sample: models.Sample) -> list[models.Library]:
    """Libraries of the sample whose name is the sample's name: they are renamed with it."""
    return list(session.scalars(
        sa.select(models.Library)
        .join(models.links.SampleLibraryLink, models.links.SampleLibraryLink.library_id == models.Library.id)
        .where(
            models.links.SampleLibraryLink.sample_id == sample.id,
            models.Library.sample_name == sample.name,
        )
        .order_by(models.Library.id)
    ))


def rename(session: SyncSession, sample: models.Sample, new_name: str) -> None:
    """Rename the sample and the libraries named after it (their library name is derived)."""
    if new_name == sample.name:
        return
    for library in libraries_named_after(session, sample):
        library.sample_name = new_name
    sample.name = new_name
