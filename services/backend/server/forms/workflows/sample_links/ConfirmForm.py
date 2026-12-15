from dataclasses import dataclass, field

import pandas as pd
import sqlalchemy as sa
from fastapi import Depends, Response

from opengsync_db import models, queries as Q, SyncSession, categories as C, actions

from ....core import dependencies, exceptions as exc, overview
from ....core.context import ctx
from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from ...common import sample_columns
from .SampleLinksWorkflow import SampleLinksWorkflowStep, SampleLinksWorkflow, MUX_COLUMNS

SLL = models.links.SampleLibraryLink

# Changing the samples of these libraries changes what is demultiplexed
LATE_LIBRARY_STATUSES = {C.LibraryStatus.POOLED.id, C.LibraryStatus.SEQUENCED.id, C.LibraryStatus.SHARED.id, C.LibraryStatus.ARCHIVED.id}
RECEIVED_REQUEST_STATUSES = {
    C.SeqRequestStatus.SAMPLES_RECEIVED, C.SeqRequestStatus.PREPARED, C.SeqRequestStatus.DATA_PROCESSING, C.SeqRequestStatus.FINISHED,
}


def mux_dict(mux_type_id, values: pd.Series | dict) -> dict | None:
    """The mux of a link of a library multiplexed with ``mux_type_id``: its type's fields from ``mux_<field>``."""
    if pd.isna(mux_type_id):
        return None
    result = {}
    for key in C.MUXType.get(int(mux_type_id)).mux_columns:
        value = values.get(f"mux_{key}")
        result[key] = None if value is None or pd.isna(value) else str(value)
    return result


def _current_mux(link: models.links.SampleLibraryLink, mux_type_id) -> dict | None:
    if pd.isna(mux_type_id):
        return None
    return {key: (link.mux or {}).get(key) for key in C.MUXType.get(int(mux_type_id)).mux_columns}


def new_sample_status(seq_request: models.SeqRequest | None) -> C.SampleStatus | None:
    """As when annotating libraries: no specimen for pooled libraries; stored once the request's samples are."""
    if seq_request is None:
        return C.SampleStatus.DRAFT
    if seq_request.submission_type == C.SubmissionType.POOLED_LIBRARIES:
        return None
    if seq_request.status in RECEIVED_REQUEST_STATUSES:
        return C.SampleStatus.STORED
    return C.SampleStatus.DRAFT


@dataclass
class Changes:
    links: pd.DataFrame
    """The new layout: a row per link, ``state`` one of 'added', 'mux changed', 'new sample', 'reused', 'unchanged'."""
    removed: pd.DataFrame
    """Links of the selected libraries that are removed."""
    orphans: pd.DataFrame
    """Samples of removed links that have no library left (sample_id, sample_name)."""
    new_samples: pd.DataFrame
    affected_library_ids: set[int] = field(default_factory=set)
    """Libraries with a changed link."""
    warnings: list[str] = field(default_factory=list)

    @property
    def num_changed(self) -> int:
        return int((self.links["state"] != "unchanged").sum()) + len(self.removed)


def compute_changes(workflow: SampleLinksWorkflow, session: SyncSession) -> Changes:
    library_table = workflow.tables["library_table"]
    original = workflow.tables["original_links"].copy()
    original["library_id"] = original["library_id"].astype(int)
    original["sample_id"] = original["sample_id"].astype(int)
    mux_types = dict(zip(library_table["library_id"].astype(int), library_table["mux_type_id"]))

    new_samples = workflow.tables.get("new_sample_table")
    if new_samples is None or not workflow.has_new_samples():
        new_samples = pd.DataFrame(columns=["sample_name", "sample_id", "project_id", "organism_id", "organism_name"])
    reused = {
        name: int(sample_id) for name, sample_id in zip(new_samples["sample_name"], new_samples["sample_id"]) if pd.notna(sample_id)
    }

    links = workflow.link_rows()
    links["effective_id"] = pd.array([
        int(sample_id) if pd.notna(sample_id) else reused.get(name)
        for sample_id, name in zip(links["sample_id"], links["sample_name"])
    ], dtype="Int64")

    original_by_pair = {(int(row["library_id"]), int(row["sample_id"])): row for _, row in original.iterrows()}
    states = []
    for _, row in links.iterrows():
        if pd.isna(row["effective_id"]):
            states.append("new sample")
            continue
        pair = (int(row["library_id"]), int(row["effective_id"]))
        if (before := original_by_pair.get(pair)) is None:
            states.append("reused" if pd.isna(row["sample_id"]) else "added")
        elif mux_dict(row["mux_type_id"], before) != mux_dict(row["mux_type_id"], row):
            states.append("mux changed")
        else:
            states.append("unchanged")
    links["state"] = states

    final_pairs = {
        (int(library_id), int(sample_id))
        for library_id, sample_id in zip(links["library_id"], links["effective_id"]) if pd.notna(sample_id)
    }
    is_removed = pd.Series([
        (int(library_id), int(sample_id)) not in final_pairs
        for library_id, sample_id in zip(original["library_id"], original["sample_id"])
    ], index=original.index, dtype=bool)
    removed = original.loc[is_removed].merge(library_table[["library_id", "library_name"]], on="library_id", how="left")

    # A sample keeps its links to libraries that were not selected; after the edit it has those plus the new layout
    orphans = pd.DataFrame(columns=["sample_id", "sample_name"])
    if not removed.empty:
        removed_ids = sorted({int(sample_id) for sample_id in removed["sample_id"]})
        totals = dict(session.execute(
            sa.select(SLL.sample_id, sa.func.count()).where(SLL.sample_id.in_(removed_ids)).group_by(SLL.sample_id)
        ).all())
        before_counts = original["sample_id"].value_counts()
        after_counts = links["effective_id"].dropna().astype(int).value_counts()
        orphan_ids = [
            sample_id for sample_id in removed_ids
            if totals.get(sample_id, 0) - before_counts.get(sample_id, 0) + after_counts.get(sample_id, 0) == 0
        ]
        orphans = removed[removed["sample_id"].isin(orphan_ids)][["sample_id", "sample_name"]].drop_duplicates("sample_id")

    warnings = []
    changed_library_ids = set(links.loc[links["state"] != "unchanged", "library_id"].astype(int)) | set(removed["library_id"].astype(int))
    late = library_table[library_table["library_id"].astype(int).isin(changed_library_ids) & library_table["status_id"].isin(LATE_LIBRARY_STATUSES)]
    if not late.empty:
        warnings.append(
            "These libraries are already pooled or sequenced, their demultiplexing changes: " + ", ".join(late["library_name"]) + "."
        )
    # The libraries of a sample pool (e.g. gene expression and its multiplexing library) usually share their samples
    for pool, pool_links in links.groupby("sample_pool"):
        sample_sets = {frozenset(group["sample_key"]) for _, group in pool_links.groupby("library_id")}
        if len(sample_sets) > 1:
            warnings.append(f"The libraries of sample pool '{pool}' do not all have the same samples.")

    return Changes(
        links=links, removed=removed, orphans=orphans, new_samples=new_samples,
        affected_library_ids=changed_library_ids, warnings=warnings,
    )


GRAPH_CHANGES = {"added": "added", "reused": "added", "new sample": "added", "mux changed": "mux", "unchanged": None}
GRAPH_NOTES = {"reused": "reused", "new sample": "new"}


def overview_links(changes: Changes) -> list[dict]:
    """The links of the libraries with changes, removed ones included, for ``overview.sample_links_graph``."""
    projects = dict(zip(changes.new_samples["sample_name"], changes.new_samples["project_id"]))
    orphans = set(changes.orphans["sample_id"].astype(int))
    links = []
    for _, row in changes.links[changes.links["library_id"].isin(changes.affected_library_ids)].iterrows():
        project_id = row["project_id"] if pd.notna(row["sample_id"]) else projects.get(row["sample_name"])
        links.append({
            "library_id": int(row["library_id"]),
            "sample_id": int(row["effective_id"]) if pd.notna(row["effective_id"]) else None,
            "sample_name": row["sample_name"],
            "project_id": int(project_id) if project_id is not None and pd.notna(project_id) else None,
            "change": GRAPH_CHANGES[row["state"]],
            "note": GRAPH_NOTES.get(row["state"]),
        })
    for _, row in changes.removed.iterrows():
        links.append({
            "library_id": int(row["library_id"]),
            "sample_id": int(row["sample_id"]),
            "sample_name": row["sample_name"],
            "project_id": int(row["project_id"]) if pd.notna(row["project_id"]) else None,
            "change": "removed",
            "note": "no libraries left" if int(row["sample_id"]) in orphans else None,
        })
    return links


def _records(df: pd.DataFrame, columns: list[str]) -> list[dict]:
    """Rows for the template, empty cells as None."""
    df = df.reindex(columns=columns).astype(object)
    return df.where(df.notna(), None).to_dict("records")


def _project_names(project_ids: pd.Series) -> dict[int, str]:
    ids = [int(project_id) for project_id in project_ids.dropna().unique()]
    if not ids:
        return {}
    stmt = Q.project.select().where(models.Project.id.in_(ids))
    return {project.id: project.search_name() for project in ctx.session.get_all(stmt, limit=None)}


class ConfirmForm(SampleLinksWorkflowStep):
    template_path = "workflows/sample_links/confirm.html"
    # Ids of samples without libraries to delete, comma separated (checkboxes in the template)
    delete_sample_ids = inputs.string.StringInputField("delete_sample_ids", hidden=True, required=False, max_length=8192)

    def __init__(self, workflow: SampleLinksWorkflow) -> None:
        super().__init__(workflow=workflow)
        self._changes: Changes | None = None

    def changes(self, session: SyncSession) -> Changes:
        if self._changes is None:
            self._changes = compute_changes(self.workflow, session)
        return self._changes

    def prepare_context(self) -> None:
        changes = self.changes(ctx.session)
        library_table = self.workflow.tables["library_table"]
        libraries = []
        for _, library in library_table.iterrows():
            group = changes.links[changes.links["library_id"] == int(library["library_id"])]
            libraries.append({
                "name": library["library_name"],
                "pool": library["sample_pool"],
                "mux_type": C.MUXType.get(int(library["mux_type_id"])).abbreviation if pd.notna(library["mux_type_id"]) else None,
                "status": C.LibraryStatus.get(int(library["status_id"])),
                "links": _records(group, ["sample_label", "state", *MUX_COLUMNS]),
            })
        self._context["libraries"] = libraries
        self._context["removed"] = _records(changes.removed, ["library_name", "sample_name", "sample_id", *MUX_COLUMNS])
        self._context["orphans"] = _records(changes.orphans, ["sample_id", "sample_name"])
        new_samples = changes.new_samples
        attributes = [col for col in new_samples.columns if col.startswith("_attr_")]
        self._context["new_samples"] = _records(new_samples, ["sample_name", "sample_id", "project_id", "organism_id", "organism_name", *attributes])
        self._context["attribute_columns"] = {col: col.removeprefix("_attr_").replace("_", " ").title() for col in attributes}
        self._context["project_names"] = _project_names(new_samples["project_id"])
        self._context["organism_names"] = sample_columns.organism_names(
            [int(organism_id) for organism_id in new_samples["organism_id"].dropna()]
        ) if new_samples["organism_id"].notna().any() else {}
        self._context["overview"] = overview.sample_links_graph(ctx.session, overview_links(changes), insider=True)
        self._context["warnings"] = changes.warnings
        self._context["num_changed"] = changes.num_changed
        self._context["delete_ids"] = self.selected_delete_ids()

    def selected_delete_ids(self) -> set[int]:
        value = self.delete_sample_ids.data or ""
        return {int(part) for part in str(value).split(",") if part.strip().isdigit()}

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "ConfirmForm" = Depends(ConfirmForm.Init()),
        ) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "ConfirmForm" = Depends(ConfirmForm.Validate()),
            user: models.User = Depends(dependencies.require_user),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            workflow = form.workflow
            library_table = workflow.tables["library_table"]
            library_ids = [int(library_id) for library_id in library_table["library_id"]]
            mux_types = dict(zip(library_table["library_id"].astype(int), library_table["mux_type_id"]))

            for library_id in library_ids:
                if session.get_access_level(Q.library.permissions(library_id, user.id)) < C.AccessLevel.INSIDER:
                    raise exc.NoPermissionsException("You do not have permission to edit the samples of these libraries.")

            # The layout was planned from the links when the libraries were selected
            current = session.get_all(sa.select(SLL).where(SLL.library_id.in_(library_ids)), limit=None)
            original = workflow.tables["original_links"]
            planned_from = {
                (int(row["library_id"]), int(row["sample_id"]), str(mux_dict(mux_types[int(row["library_id"])], row)))
                for _, row in original.iterrows()
            }
            now = {
                (link.library_id, link.sample_id, str(_current_mux(link, mux_types[link.library_id])))
                for link in current
            }
            if planned_from != now:
                form.add_general_error(
                    "The samples of these libraries changed since this edit started. Please close it and start again."
                )
                raise exc.FormValidationException(form)

            changes = form.changes(session)

            # New samples, and the samples new names turned out to be
            sample_ids: dict[str, int] = {}
            for _, row in changes.new_samples.iterrows():
                if pd.notna(row["sample_id"]):
                    sample_ids[row["sample_name"]] = int(row["sample_id"])
                    continue
                project = session.get_one(Q.project.select(id=int(row["project_id"])))
                if pd.notna(row["organism_id"]):
                    organism = session.get_one(Q.organism.select(id=int(row["organism_id"])))
                else:
                    organism = actions.get_or_create_organism(session, str(row["organism_name"]))
                first_link = changes.links[changes.links["sample_name"].eq(row["sample_name"]) & changes.links["sample_id"].isna()].iloc[0]
                library = session.get_one(Q.library.select(id=int(first_link["library_id"])))
                sample = session.save(Q.sample.create(
                    name=row["sample_name"],
                    owner_id=project.owner_id,
                    project_id=project.id,
                    status=new_sample_status(library.seq_request),
                    organism_id=organism.id,
                ), flush=True)
                sample_columns.set_sample_attributes(sample, {key: row[key] for key in row.index if str(key).startswith("_attr_")})
                session.save(sample)
                sample_ids[row["sample_name"]] = sample.id

            current_by_pair = {(link.library_id, link.sample_id): link for link in current}
            final_pairs = set()
            for _, row in changes.links.iterrows():
                library_id = int(row["library_id"])
                sample_id = int(row["effective_id"]) if pd.notna(row["effective_id"]) else sample_ids[row["sample_name"]]
                final_pairs.add((library_id, sample_id))
                mux = mux_dict(row["mux_type_id"], row)
                if (link := current_by_pair.get((library_id, sample_id))) is None:
                    actions.link_sample_library(session, sample_id=sample_id, library_id=library_id, mux=mux, flush=False)
                elif mux is not None and _current_mux(link, row["mux_type_id"]) != mux:
                    # Other keys of the mux (e.g. QC) stay
                    link.mux = {**(link.mux or {}), **mux}

            for pair, link in current_by_pair.items():
                if pair not in final_pairs:
                    session.delete(link)
            session.flush()

            num_deleted = 0
            for sample_id in form.selected_delete_ids() & set(changes.orphans["sample_id"].astype(int)):
                if session.count(sa.select(SLL).where(SLL.sample_id == sample_id)) == 0:
                    session.delete(session.get_one(Q.sample.select(id=sample_id)))
                    num_deleted += 1

            counts = changes.links["state"].value_counts()
            message = (
                f"Sample links saved: {counts.get('added', 0) + counts.get('reused', 0) + counts.get('new sample', 0)} added, "
                f"{len(changes.removed)} removed, {counts.get('mux changed', 0)} re-multiplexed, "
                f"{(changes.new_samples['sample_id'].isna()).sum()} new samples"
            )
            if num_deleted:
                message += f", {num_deleted} samples deleted"
            return workflow.complete_response(message + ".")
        return route
