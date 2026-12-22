import sqlalchemy as sa
from fastapi import Depends, Response
from sqlalchemy import orm

from opengsync_db import models, SyncSession, categories as C, actions

from ....core import dependencies, exceptions as exc, responses
from ....core.context import ctx
from ...HTMXForm import RouteFunc, htmx_route
from .LibraryCancelWorkflow import LibraryCancelWorkflowStep, EXPIRED


def _count(n: int, singular: str, plural: str) -> str:
    return f"{n} {singular if n == 1 else plural}"


class ConfirmForm(LibraryCancelWorkflowStep):
    template_path = "workflows/library_cancel/confirm.html"

    def plan(self, session: SyncSession) -> actions.LibraryCancellation:
        metadata = self.workflow.metadata
        if metadata.get("library_ids") is None or metadata.get("status_id") is None:
            raise exc.BadRequestException(EXPIRED)
        libraries = session.scalars(
            sa.select(models.Library)
            .where(models.Library.id.in_(metadata["library_ids"]))
            .options(orm.selectinload(models.Library.seq_request), orm.selectinload(models.Library.pool))
            .order_by(models.Library.id)
        ).all()
        return actions.plan_library_cancellation(session, libraries, C.LibraryStatus.get(metadata["status_id"]))

    @staticmethod
    def _reviewed(plan: actions.LibraryCancellation) -> list[list]:
        """Everything the review shows as changing, to notice when it is no longer what would be saved."""
        return [["library", library.id, library.status.id, plan.status.id] for library in plan.libraries] + [
            [change.entity.name, change.obj.id, change.src.id, change.dst.id] for change in plan.changes
        ]

    def prepare_context(self) -> None:
        plan = self.plan(ctx.session)
        self.workflow.metadata["reviewed"] = self._reviewed(plan)
        self.workflow.save()

        def rows(entity: str, records: list) -> list[dict]:
            return [
                {"record": record, "changes": [c for c in plan.changes if c.entity.name == entity and c.obj.id == record.id]}
                for record in records
            ]

        self._context |= {
            "plan": plan,
            "comment": self.workflow.metadata.get("comment"),
            "requests": rows("seq_request", plan.seq_requests),
            "projects": rows("project", plan.projects),
            "in_experiment": [library for library in plan.libraries if library.experiment_id is not None],
            "never_sequenced": [
                library for library in plan.changed_libraries if library.status not in C.LibraryStatus.sequenced()
            ] if plan.status == C.LibraryStatus.ARCHIVED else [],
        }

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "ConfirmForm" = Depends(ConfirmForm.Validate()),
            user: models.User = Depends(dependencies.require_user),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            workflow = form.workflow
            plan = form.plan(session)
            workflow.check_libraries(session, form, user.id, plan.libraries)
            if form._reviewed(plan) != workflow.metadata.get("reviewed"):
                form.add_general_error("Statuses changed since this review was opened. Please check the updated review and confirm again.")
                raise exc.FormValidationException(form)

            num_changed = len(plan.changed_libraries)
            actions.cancel_libraries(session, plan.libraries, plan.status, author=user, comment=workflow.metadata.get("comment"))

            message = f"{_count(num_changed, 'library', 'libraries')} {plan.status.label.lower()}"
            if num_archived := sum(c.entity.name == "seq_request" and c.dst == C.SeqRequestStatus.ARCHIVED for c in plan.changes):
                message += f", {_count(num_archived, 'request', 'requests')} archived"
            workflow.complete()
            return responses.htmx_response(redirect=workflow.next_url, flash=responses.flash(f"{message}.", "success"))
        return route
