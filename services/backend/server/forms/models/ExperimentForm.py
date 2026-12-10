from typing import Literal

from fastapi import Depends, Request, Response

from opengsync_db import queries as Q, SyncSession, models, categories as C
from opengsync_db.transitions import run_operation, create as create_ops, manual as manual_ops

from ...core import responses, dependencies, exceptions as exc, plan_board
from ...core.context import ctx
from ...components import inputs
from ..HTMXForm import HTMXForm, RouteFunc, FormFunc, htmx_route


class ExperimentForm(HTMXForm):
    template_path = "forms/experiment.html"
    status_comment = inputs.string.StringInputField(
        "Reason for status change (optional)", required=False, max_length=512, hidden=True,
        placeholder="Stored in the status history",
    )

    name = inputs.string.StringInputField("Experiment Name", max_length=models.Experiment.name.type.length, placeholder="e.g., EXP_2024_001")
    workflow = inputs.selectable.SelectableInputField("Workflow", options=C.ExperimentWorkFlow.as_selectable(),)
    sequencer = inputs.searchable.SearchableInputField("Sequencer", route="search_sequencers",)
    operator = inputs.searchable.SearchableInputField("Operator", route="search_users")
    status = inputs.selectable.SelectableInputField("Status", options=C.ExperimentStatus.as_selectable(), default=C.ExperimentStatus.DRAFT.id)
    r1_cycles = inputs.numeric.IntInputField("R1 Cycles", required=False, ge=0)
    r2_cycles = inputs.numeric.IntInputField("R2 Cycles", required=False, ge=0)
    i1_cycles = inputs.numeric.IntInputField("I1 Cycles", required=False, ge=0)
    i2_cycles = inputs.numeric.IntInputField("I2 Cycles", required=False, ge=0)

    def __init__(
        self, form_type: Literal["create", "edit"], experiment: models.Experiment | None,
        flow_cell_design: models.FlowCellDesign | None = None,
    ) -> None:
        super().__init__()
        self.form_type = form_type
        self.experiment = experiment
        self.flow_cell_design = flow_cell_design
        """Create only: the planning board's flow cell plan this experiment is made from."""
        self._context["flow_cell_design"] = flow_cell_design
        self._context["open_plans"] = []
        self._context["plan_workflow"] = plan_board.plan_workflow
        self._context["plan_experiment_blocker"] = plan_board.experiment_blocker
        # as the board shows them: the pools' cycles from their libraries' read structures, else the card's
        self._context["plan_cycles"] = lambda plan: plan_board.plan_cycles(ctx.session, plan)
        if experiment is None and form_type == "edit":
            raise ValueError("Experiment must be provided for edit form.")
        elif experiment is not None and form_type == "create":
            raise ValueError("Experiment must not be provided for create form.")

        if form_type == "create":
            self.post_url = responses.url_for("ExperimentForm.Create")
            if flow_cell_design is not None:
                self.post_url = responses.url_for("ExperimentForm.Create").include_query_params(flow_cell_design_id=flow_cell_design.id)
        else:
            assert experiment is not None
            self.post_url = responses.url_for("ExperimentForm.Edit", experiment_id=experiment.id)

    @classmethod
    def Init(cls, form_type: Literal["create", "edit"]) -> FormFunc:
        def dependency(
            request: Request,
            experiment_id: int | None = None,
            flow_cell_design_id: int | None = None,
            session: SyncSession = Depends(dependencies.db_session)
        ) -> "ExperimentForm":
            if form_type == "create" and flow_cell_design_id is None and request.method == "POST":
                # the flow cell design picked in the form (the board's button passes it in the URL instead)
                value = str((getattr(request.state, "form_data", None) or {}).get("flow_cell_design_id") or "").strip()
                flow_cell_design_id = int(value) if value.isdigit() else None
            if form_type == "edit" and experiment_id is None:
                raise exc.BadRequestException("Experiment ID must be provided for edit form.")
            
            experiment = None
            if form_type != "create" and experiment_id is not None:  # a create form ignores a stray id
                experiment = session.get_one(Q.experiment.select(id=experiment_id))
            flow_cell_design = None
            if form_type == "create" and flow_cell_design_id is not None:
                flow_cell_design = session.get_one(Q.flow_cell_design.select(id=flow_cell_design_id))
                if flow_cell_design.experiment_id is not None:
                    raise exc.BadRequestException(f"{flow_cell_design.name} is already an experiment")
                if (blocker := plan_board.experiment_blocker(flow_cell_design)) is not None:
                    raise exc.BadRequestException(f"{flow_cell_design.name} cannot become an experiment yet: {blocker}")
            form = ExperimentForm(form_type=form_type, experiment=experiment, flow_cell_design=flow_cell_design)
            if form_type == "create":
                form._context["open_plans"] = plan_board.open_plans(session)
            return form
        
        return dependency

    @htmx_route("GET", "/{experiment_id}/edit", name="Edit")
    def RenderEdit(cls) -> RouteFunc:
        def route(
            form: "ExperimentForm" = Depends(ExperimentForm.Init(form_type="edit")),
            current_user: models.User = Depends(dependencies.require_insider),
        ):
            if form.experiment is None:
                raise exc.BadRequestException("Experiment ID must be provided for edit form.")
            
            form.name.data = form.experiment.name
            form.workflow.data = form.experiment.workflow.id
            form.sequencer.data = form.experiment.sequencer_id
            form.operator.data = form.experiment.operator_id
            form.status.data = form.experiment.status.id
            form.status_comment.hidden = bool(form.status.read_only)
            form.r1_cycles.data = form.experiment.r1_cycles
            form.r2_cycles.data = form.experiment.r2_cycles
            form.i1_cycles.data = form.experiment.i1_cycles
            form.i2_cycles.data = form.experiment.i2_cycles
            return form.make_response()
        return route

    @htmx_route("GET", "/create", name="Create")
    def RenderCreate(cls) -> RouteFunc:
        def route(
            form: "ExperimentForm" = Depends(ExperimentForm.Init(form_type="create")),
            current_user: models.User = Depends(dependencies.require_insider),
        ):
            form.operator.data = current_user.id
            if (plan := form.flow_cell_design) is not None:
                # prefilled from the planning board's plan; every field stays editable
                form.name.data = plan.name
                if (workflow := plan_board.default_workflow(plan.stored_flow_cell_type, plan.shared_lanes)) is not None:
                    form.workflow.data = workflow.id
                if (cycles := plan_board.plan_cycles(ctx.session, plan)) is not None:
                    r1, i1, i2, r2 = cycles
                    form.r1_cycles.data = r1 or None
                    form.i1_cycles.data = i1 or None
                    form.i2_cycles.data = i2 or None
                    form.r2_cycles.data = r2 or None
            return form.make_response()
        return route

    @htmx_route("POST", "/{experiment_id}/edit", name="Edit")
    def Edit(cls) -> RouteFunc:
        def submit(
            session: SyncSession = Depends(dependencies.db_session),
            _ = Depends(dependencies.require_insider),
            form: "ExperimentForm" = Depends(ExperimentForm.Validate(form_type="edit")),
        ) -> Response:
            if form.experiment is None:
                raise exc.BadRequestException("Experiment ID must be provided for edit form.")

            sequencer = session.get_one(Q.sequencer.select(id=form.sequencer.data))
            operator = session.get_one(Q.user.select(id=form.operator.data))

            if session.exists(
                Q.experiment.select(name=form.name.data).where(models.Experiment.id != form.experiment.id)
            ):
                form.name.errors.append("An experiment with this name already exists.")
                raise exc.FormValidationException(form)

            try:
                workflow = C.ExperimentWorkFlow.get(form.workflow.data)
                status = C.ExperimentStatus.get(form.status.data)
            except ValueError as e:
                form.workflow.errors.append(str(e))
                raise exc.FormValidationException(form)

            with run_operation(session, manual_ops.EDIT_EXPERIMENT, subject=form.experiment, comment=form.status_comment.data):
                form.experiment.name = form.name.data
                form.experiment.workflow = workflow
                form.experiment.sequencer_id = sequencer.id
                form.experiment.operator_id = operator.id
                form.experiment.status = status
                form.experiment.r1_cycles = form.r1_cycles.data
                form.experiment.r2_cycles = form.r2_cycles.data
                form.experiment.i1_cycles = form.i1_cycles.data
                form.experiment.i2_cycles = form.i2_cycles.data
                session.save(form.experiment)
            return responses.htmx_response(
                redirect=responses.url_for("experiment_page", experiment_id=form.experiment.id),
                flash=responses.flash("Experiment Updated!", "success"),
            )
        return submit

    @htmx_route("POST", "/create", name="Create")
    def Create(cls) -> RouteFunc:
        def submit(
            session: SyncSession = Depends(dependencies.db_session),
            _ = Depends(dependencies.require_insider),
            form: "ExperimentForm" = Depends(ExperimentForm.Validate(form_type="create")),
        ) -> Response:
            sequencer = session.get_one(Q.sequencer.select(id=form.sequencer.data))
            operator = session.get_one(Q.user.select(id=form.operator.data))

            if session.exists(Q.experiment.select(name=form.name.data)):
                form.name.errors.append("An experiment with this name already exists.")
                raise exc.FormValidationException(form)

            try:
                workflow = C.ExperimentWorkFlow.get(form.workflow.data)
                status = C.ExperimentStatus.get(form.status.data)
            except ValueError as e:
                form.workflow.errors.append(str(e))
                raise exc.FormValidationException(form)

            with run_operation(session, create_ops.EXPERIMENT_CREATE):
                experiment = session.save(Q.experiment.create(
                    name=form.name.data,
                    workflow=workflow,
                    sequencer_id=sequencer.id,
                    operator_id=operator.id,
                    status=status,
                    r1_cycles=form.r1_cycles.data,
                    r2_cycles=form.r2_cycles.data,
                    i1_cycles=form.i1_cycles.data,
                    i2_cycles=form.i2_cycles.data,
                ), flush=True)

            if (plan := form.flow_cell_design) is not None:
                # the plan stays attached (locked on the board from now on); its pools, all LIMS pools (checked when
                # the form was opened), are added as "Select pools" would (separate lanes: also on their planned
                # lanes, as on the experiment page)
                plan.experiment_id = experiment.id
                plan.shared_lanes = workflow.combined_lanes
                plan.stored_flow_cell_type = workflow.flow_cell_type
                for design in plan.pool_designs:
                    plan_board.add_to_experiment(session, design, experiment)
                session.save(plan, flush=True)

            return responses.htmx_response(
                redirect=responses.url_for("experiment_page", experiment_id=experiment.id),
                flash=responses.flash("Experiment Created!", "success"),
            )
        return submit
