"""Read-only run settings and job attempts for the plan owner."""

from __future__ import annotations

import json
from typing import Any

from nicegui import ui

from openscientist.job.types import JobStatus
from openscientist.osai.launch import PlanJobs, plan_jobs
from openscientist.osai.plan import resolve_plan
from openscientist.webapp_components.components.common import STATUS_COLORS
from openscientist.webapp_components.pages.job_detail.plan_editor import PlanEditor
from openscientist.webapp_components.utils.permissions import current_job_access

_SETTINGS = (
    "agent",
    "skills",
    "tools",
    "mcp_servers",
    "depends_on",
    "uses_data",
    "use_hypotheses",
    "investigation_mode",
    "max_iterations",
)


def _render_changes(
    label: str, before: dict[str, Any] | None, after: dict[str, Any] | None
) -> None:
    if before is None and after is None:
        return
    if before is None or after is None:
        ui.label(f"{label} · Run {'added' if after else 'removed'}")
        return
    for field in _SETTINGS:
        if before[field] != after[field]:
            old = json.dumps(before[field], ensure_ascii=False)
            new = json.dumps(after[field], ensure_ascii=False)
            ui.label(f"{label} · {field} · {old} → {new}").classes(
                "font-mono break-words max-w-full"
            )
    if before["analysis_plan"] != after["analysis_plan"]:
        ui.label(f"{label} · Analysis plan changed")


def _render_snapshot(editor: PlanEditor, jobs: PlanJobs) -> None:
    ui.label(f"Plan job {editor.plan_job_id}").classes("font-mono break-all")
    ui.label(f"Loaded version {editor.version.isoformat()}").classes("break-all")
    ui.label(
        "Saved changes compare the saved settings with OSAI’s proposal. "
        "Draft changes compare the form with the loaded version."
    )
    ui.label("Open an attempt’s Research Log to inspect recorded tool inputs in a new tab.")
    proposed = {}
    if editor.proposed is not None:
        proposal = resolve_plan(editor.proposed, editor.catalog)
        proposed = {run.key: run.model_dump(mode="json") for run in proposal.runs}
    else:
        ui.label("The original proposal is unavailable.")
    saved = {run.key: run.model_dump(mode="json") for run in editor.saved.runs}
    draft = {run["key"]: run for run in editor.working["runs"]}
    for key in dict.fromkeys([*draft, *saved, *proposed, *jobs.runs]):
        ui.separator()
        ui.label(f"Run {key}").classes("font-bold font-mono")
        if key in draft:
            ui.label(f"Agent {draft[key]['agent']}").classes("font-mono")
        if editor.proposed is not None:
            _render_changes("Saved", proposed.get(key), saved.get(key))
        _render_changes("Draft", saved.get(key), draft.get(key))
        attempts = jobs.of(key).jobs
        if not attempts:
            ui.label("No visible attempts").classes("text-gray-600")
        for number, job in enumerate(attempts, start=1):
            with ui.row().classes("items-center gap-2"):
                ui.label(f"Attempt {number}")
                status = JobStatus(job.status)
                ui.badge(status.value.replace("_", " "), color=STATUS_COLORS.get(status, "gray"))
                ui.label(f"Created {job.created_at.isoformat(timespec='seconds')}")
            ui.link(f"Research Log · {job.id}", f"/job/{job.id}?tab=log", new_tab=True).classes(
                "break-all"
            )


def render_plan_details(editor: PlanEditor) -> None:
    with ui.dialog() as dialog, ui.card().classes("w-full max-w-2xl"):
        with ui.row().classes("w-full items-center justify-between"):
            ui.label("Developer details").classes("text-h6")
            ui.button("Close details", on_click=dialog.close).props("flat")
        content = ui.column().classes("w-full gap-2 text-sm")

    async def show() -> None:
        access = await current_job_access(editor.context.job_id, editor.context.user_id)
        if access is None or not access.is_owner:
            ui.notify("Refresh the page to check access.", type="warning")
            return
        jobs = await plan_jobs(editor.plan_job_id, editor.user_id)
        content.clear()
        with content:
            _render_snapshot(editor, jobs)
        dialog.open()

    ui.button("Developer details", icon="code", on_click=show).props("flat")
