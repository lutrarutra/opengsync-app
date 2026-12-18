import sqlalchemy as sa

from ..models import Library, Sample, links, User, SeqRequest, Project
from ..categories import (
    LibraryStatus, AccessLevel, SeqRequestStatus, SampleStatus, ProjectStatus
)
from ..core import utils


def create(
    name: str,
    owner_id: int,
    project_id: int,
    status: SampleStatus | None,
    organism_id: int,
) -> Sample:
    return Sample(
        name=name.strip(),
        project_id=project_id,
        owner_id=owner_id,
        status=status,
        organism_id=organism_id,
    )


def access_level(user_id: int) -> sa.ColumnElement[AccessLevel]:
    is_admin = sa.select(1).where(User.id == user_id, User.is_admin)
    is_insider = sa.select(1).where(User.id == user_id, User.is_insider)

    is_owner_or_group_member = sa.select(1).where(
        Sample.project_id == Project.id,
        sa.or_(
            Project.owner_id == user_id,
            sa.select(1).where(
                (links.UserAffiliation.user_id == user_id) &
                (links.UserAffiliation.group_id == Project.group_id)
            ).correlate_except(links.UserAffiliation).exists(),
        ),
    ).correlate_except(Project)

    has_write_access = sa.select(1).where(
        Sample.project_id == Project.id,
        Project.status == ProjectStatus.DRAFT,
        # Rejected samples can only be edited by insiders
        Sample.status.is_distinct_from(SampleStatus.REJECTED),
        sa.or_(
            Project.owner_id == user_id,
            sa.select(1).where(
                (links.UserAffiliation.user_id == user_id) &
                (links.UserAffiliation.group_id == Project.group_id)
            ).correlate_except(links.UserAffiliation).exists(),
        ),
    ).correlate_except(Project)

    return sa.case(
        (sa.exists(is_admin), AccessLevel.ADMIN),
        (sa.exists(is_insider), AccessLevel.INSIDER),
        (sa.exists(has_write_access), AccessLevel.WRITE),
        (sa.exists(is_owner_or_group_member), AccessLevel.READ),
        else_=AccessLevel.NONE
    )


def search(
    name: str | None = None,
    owner_name: str | None = None,
    name_weight: float = 0.5,
    owner_name_weight: float = 0.5,
    statement: sa.Select[Sample] = sa.select(Sample),
) -> sa.Select[Sample]:
    filter_conditions: list[sa.ColumnElement[bool]] = []
    relevance = sa.literal(0.0)

    if name is not None:
        filter_conditions.append(utils.safe_trgm_search(Sample.name, name))
        relevance += sa.func.similarity(Sample.name, name) * name_weight

    if owner_name is not None:
        full_name = sa.func.concat(User.first_name, ' ', User.last_name)
        filter_conditions.append(utils.safe_trgm_search(full_name, owner_name))
        relevance += sa.func.similarity(full_name, owner_name) * owner_name_weight

    if not filter_conditions:
        return statement

    statement = statement.where(sa.or_(*filter_conditions))

    if owner_name is not None:
        statement = statement.join(User, Sample.owner_id == User.id)

    return statement.order_by(sa.nulls_last(relevance.desc()))


def select(
    id: int | None = None,
    name: str | None = None,
    user_id: int | None = None,
    project_id: int | None = None,
    library_id: int | None = None,
    pool_id: int | None = None,
    seq_request_id: int | None = None,
    lab_prep_id: int | None = None,
    status: SampleStatus | None = None,
    status_in: list[SampleStatus] | None = None,
    viewer_id: int | None = None,
    statement: sa.Select[Sample] = sa.select(Sample),
) -> sa.Select[Sample]:
    return statement.where(*where_clauses(
        id=id,
        name=name,
        user_id=user_id,
        project_id=project_id,
        library_id=library_id,
        pool_id=pool_id,
        seq_request_id=seq_request_id,
        lab_prep_id=lab_prep_id,
        status=status,
        status_in=status_in,
        viewer_id=viewer_id,
    ))


def permissions(sample_id: int, user_id: int) -> sa.Select[AccessLevel]:
    return sa.select(access_level(user_id)).where(Sample.id == sample_id)


def has_sequenced_library() -> sa.ColumnElement[bool]:
    """The sample has a library that was sequenced (LibraryStatus.sequenced)."""
    return sa.select(1).where(
        links.SampleLibraryLink.sample_id == Sample.id,
        Library.id == links.SampleLibraryLink.library_id,
        Library.status.in_(LibraryStatus.sequenced()),
    ).correlate_except(links.SampleLibraryLink, Library).exists()


def edit_access_level(user_id: int) -> sa.ColumnElement[AccessLevel]:
    """Access for editing a sample's name, organism and project: ``access_level``, except that a sample
    with a sequenced library is read-only for everyone but admins, because its data is already delivered
    under the old values."""
    level = access_level(user_id)
    return sa.case(
        (
            sa.and_(has_sequenced_library(), level < AccessLevel.ADMIN),
            sa.func.least(level, AccessLevel.READ),
        ),
        else_=level,
    )


def edit_permissions(sample_id: int, user_id: int) -> sa.Select[AccessLevel]:
    return sa.select(edit_access_level(user_id)).where(Sample.id == sample_id)


def where_clauses(
    id: int | None = None,
    name: str | None = None,
    user_id: int | None = None,
    project_id: int | None = None,
    library_id: int | None = None,
    pool_id: int | None = None,
    viewer_id: int | None = None,
    seq_request_id: int | None = None,
    lab_prep_id: int | None = None,
    status: SampleStatus | None = None,
    status_in: list[SampleStatus] | None = None,
) -> list[sa.ColumnElement[bool]]:
    """Return WHERE clauses for filtering samples. 
    Reusable in correlated subqueries where .subquery() would break correlation.
    """
    clauses: list[sa.ColumnElement[bool]] = []

    if id is not None:
        clauses.append(Sample.id == id)

    if name is not None:
        clauses.append(Sample.name == name)

    if user_id is not None:
        clauses.append(Sample.owner_id == user_id)

    if project_id is not None:
        clauses.append(Sample.project_id == project_id)

    if library_id is not None:
        clauses.append(
            sa.select(1).where(
                (links.SampleLibraryLink.sample_id == Sample.id) &
                (links.SampleLibraryLink.library_id == library_id)
            ).correlate_except(links.SampleLibraryLink).exists()
        )

    if pool_id is not None:
        clauses.append(
            sa.select(1).where(
                (links.SampleLibraryLink.sample_id == Sample.id) &
                (Library.id == links.SampleLibraryLink.library_id) &
                (Library.pool_id == pool_id)
            ).correlate_except(links.SampleLibraryLink, Library).exists()
        )

    if lab_prep_id is not None:
        clauses.append(
            sa.select(1).where(
                (links.SampleLibraryLink.sample_id == Sample.id) &
                (Library.id == links.SampleLibraryLink.library_id) &
                (Library.lab_prep_id == lab_prep_id)
            ).correlate_except(links.SampleLibraryLink, Library).exists()
        )

    if seq_request_id is not None:
        clauses.append(
            sa.select(1).where(
                (links.SampleLibraryLink.sample_id == Sample.id) &
                (Library.id == links.SampleLibraryLink.library_id) &
                (Library.seq_request_id == seq_request_id)
            ).correlate_except(links.SampleLibraryLink, Library).exists()
        )

    if status is not None:
        clauses.append(Sample.status == status)

    if status_in is not None:
        clauses.append(Sample.status.in_(status_in))

    if viewer_id is not None:
        clauses.append(access_level(viewer_id) >= AccessLevel.READ)

    return clauses