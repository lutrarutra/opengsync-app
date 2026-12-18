"""Who may edit a library's own fields. ``library.sample_name`` is the library's name (shown as "Name");
``library.name`` is derived from it and the type (see docs/library-names.md)."""
import sqlalchemy as sa

from opengsync_db import SyncSession, models, queries as Q, categories as C

SEQUENCED_ADMIN_ONLY = "Only admins can edit sequenced libraries (their names may already be in sample sheets and FASTQ files):"


def not_editable(session: SyncSession, user_id: int, library_ids: list[int]) -> list[str]:
    """Names of the libraries the user may not edit (Q.library.edit_access_level), e.g. sequenced ones for non-admins."""
    if not library_ids:
        return []
    return list(session.scalars(
        sa.select(models.Library.name)
        .where(models.Library.id.in_(library_ids), Q.library.edit_access_level(user_id) < C.AccessLevel.WRITE)
        .order_by(models.Library.name)
    ))
