"""Read-only run settings and job attempts for the plan owner."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from uuid import UUID

from nicegui import ui
from sqlalchemy import func, select

from openscientist.database.models import Job, JobDataFile
from openscientist.database.session import thread_safe_user_session
from openscientist.job.types import JobStatus
from openscientist.osai.launch import PlanJobs, plan_jobs
from openscientist.osai.plan import RunBrief, read_brief, resolve_plan
from openscientist.webapp_components.components.common import STATUS_COLORS, feedback_pause_summary
from openscientist.webapp_components.utils.permissions import current_job_access

if TYPE_CHECKING:
    from openscientist.webapp_components.pages.job_detail.plan_editor import PlanEditor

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


def run_mode_summary(role: str, mode: str, count: float | None) -> str:
    limit = f"{count:g} iteration{'' if count == 1 else 's'}" if count else "Set iterations"
    parts = [role, mode.capitalize(), limit]
    if mode == "coinvestigate" and (pause := feedback_pause_summary(count)):
        parts.append(pause)
    return " · ".join(parts)


def _attempt_summary(job: Job, files: int) -> str:
    brief = read_brief(RunBrief, job.brief)
    role = "Role unknown"
    tools = skills = inputs = "unknown"
    if brief is not None:
        # Older briefs omit some lists. Their model defaults tell us nothing about the attempt.
        recorded = brief.model_fields_set
        role = brief.agent_name if job.brief and job.brief.get("agent_name") else brief.agent
        if "tools" in recorded:
            tools = ", ".join(brief.tools) or "none"
        if "skills" in recorded:
            skills = ", ".join(brief.skills) or "none"
        if "inputs" in recorded:
            inputs = ", ".join(item.run_key for item in brief.inputs) or "none"
    return " · ".join(
        [
            run_mode_summary(role, job.investigation_mode, job.max_iterations),
            f"{files} uploaded file{'' if files == 1 else 's'}"
            if files
            else "Uploaded data unknown",
            f"Hypotheses {'on' if job.use_hypotheses else 'off'}",
            f"Optional tools {tools}",
            f"Skills {skills}",
            f"Inputs {inputs}",
        ]
    )


async def attempt_summaries(jobs: PlanJobs, user_id: UUID) -> dict[str, str]:
    # A public child can appear in the job list without granting access to its brief.
    attempts = {
        key: job
        for key, runs in jobs.runs.items()
        if (job := runs.active or runs.latest) is not None and job.owner_id == user_id
    }
    if not attempts:
        return {}
    async with thread_safe_user_session(user_id) as session:
        rows = await session.execute(
            select(JobDataFile.job_id, func.count())
            .where(JobDataFile.job_id.in_([job.id for job in attempts.values()]))
            .group_by(JobDataFile.job_id)
        )
        files = {job_id: count for job_id, count in rows}
    return {
        key: f"Job {jobs.of(key).jobs.index(job) + 1} · {_attempt_summary(job, files.get(job.id, 0))}"
        for key, job in attempts.items()
    }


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
