from fastapi import Depends, Response

from opengsync_db import queries as Q, SyncSession, categories as C, actions

from ...core import dependencies, exceptions as exc, responses
from ...components import inputs
from ..HTMXForm import RouteFunc, htmx_route, HTMXForm, FormFunc


class SelectPoolLibrariesAction(HTMXForm):
    template_path = "actions/select-pool-libraries.html"

    selected_library_ids = inputs.tables.LibrarySelectTableField(
        "Libraries",
        "select-pool-libraries",
        status_in=[
            C.LibraryStatus.DRAFT,
            C.LibraryStatus.SUBMITTED,
            C.LibraryStatus.ACCEPTED,
            C.LibraryStatus.PREPARING,
            C.LibraryStatus.STORED,
        ],
        select_all=True,
        required=False,
        pooled=False
    )

    def __init__(
        self,
        pool_id: int,
    ) -> None:
        super().__init__()
        self.pool_id = pool_id

    @classmethod
    def Init(cls) -> "FormFunc":
        def dependency(
            pool_id: int,
            session: SyncSession = Depends(dependencies.db_session),
            _ = Depends(dependencies.require_insider),
            access_level: C.AccessLevel = Depends(dependencies.pool_permissions),
        ) -> "SelectPoolLibrariesAction":
            if (pool := session.first(Q.pool.select(id=pool_id))) is None:
                raise exc.NotFoundException()
            # loaded on a flow cell or sequenced: adding a forgotten library is a correction only admins make
            if pool.is_locked and access_level < C.AccessLevel.ADMIN:
                raise exc.NoPermissionsException("This pool is loaded on a flow cell or sequenced: only admins can add libraries to it.")
            return cls(pool_id=pool_id)
        return dependency

    @htmx_route("GET", "/select-pool-libraries/{pool_id}", name="Begin")
    def Begin(cls) -> RouteFunc:
        def route(
            form: "SelectPoolLibrariesAction" = Depends(SelectPoolLibrariesAction.Init()),
        ):
            return form.make_response()
        return route

    @htmx_route("POST", "/select-pool-libraries/{pool_id}", name="Submit")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "SelectPoolLibrariesAction" = Depends(SelectPoolLibrariesAction.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            pool = session.get_one(Q.pool.select(id=form.pool_id))
            if pool is None:
                raise exc.NotFoundException()

            for library in form.selected_library_ids.get_selected_libraries(session=session):
                actions.set_library_pool(session, library, pool)

            session.flush()

            return responses.htmx_response(
                redirect=responses.url_for("pool_page", pool_id=pool.id),
                flash=responses.flash("Libraries added to pool!", "success"),
            )
        return route