"""The owner's form for a research plan: edit, save, launch, add, combine."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from typing import Any
from uuid import UUID

from nicegui import ui
from nicegui.binding import BindableProperty

from openscientist.admin_settings import costs_visible, current_admin_settings, hide_cost_amounts
from openscientist.agent.base import WORKFLOW_CATEGORY
from openscientist.auth import is_current_user_admin
from openscientist.job.types import JobStatus
from openscientist.osai.launch import (
    LaunchError,
    PlanJobs,
    active_run_state,
    draft_run,
    finished_runs,
    launch_ready_runs,
    launch_run,
    parse_plan,
    plan_commitment,
    plan_jobs,
    run_view,
    save_plan,
    summarize_plan,
)
from openscientist.osai.plan import (
    ANALYSIS_PLAN_LABELS,
    MAX_DEPENDENCIES,
    Catalog,
    FieldPath,
    PlanSpec,
    RunSpec,
    agent_names,
    resolve_plan,
)
from openscientist.osai.store import StoredPlan
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import (
    STATUS_COLORS,
    SettingsButton,
    render_dialog_actions,
    render_field_row,
)
from openscientist.webapp_components.pages.job_detail.common import _JobDetailContext
from openscientist.webapp_components.pages.job_detail.plan_details import (
    attempt_summaries,
    run_mode_summary,
)
from openscientist.webapp_components.pages.job_detail.plan_inspector import PlanInspector
from openscientist.webapp_components.utils.client_guard import session_checked_timer
from openscientist.webapp_components.utils.permissions import (
    current_job_access,
    revalidate_session,
)

logger = logging.getLogger(__name__)

#: The plan's list fields, edited one item per line.
_LIST_FIELDS = {
    "hypotheses": "Working hypotheses",
    "success_criteria": "Success criteria",
    "limitations": "Limitations",
    "open_questions": "Open questions to settle before launching",
}
_RUN_STATUS_POLL_SECONDS = 5.0


def _job_states(jobs: PlanJobs) -> tuple[tuple[str, str, str, str], ...]:
    """What the run cards show of the jobs, compared across ticks."""
    return tuple(
        sorted(
            (key, str(job.id), str(job.owner_id), str(job.status))
            for key, run_jobs in jobs.runs.items()
            for job in run_jobs.jobs
        )
    )


def _render_job_link(text: str, job_id: UUID, status: str) -> None:
    with ui.row().classes("items-center gap-1"):
        ui.link(text, f"/job/{job_id}").classes("text-sm")
        known = JobStatus(status)
        ui.badge(known.value.replace("_", " "), color=STATUS_COLORS.get(known, "gray"))


class PlanEditor:
    """The working copy of the plan in the owner's page, and its actions.

    Fields are bound to ``working``, a JSON copy of the plan, so unsaved
    edits survive a redraw of the run list.
    """

    jobs = BindableProperty()
    is_proposal = BindableProperty()
    attempts = BindableProperty()
    iteration_limit = BindableProperty()

    def __init__(
        self,
        context: _JobDetailContext,
        stored: StoredPlan,
        plan: PlanSpec,
        jobs: PlanJobs,
    ) -> None:
        self.context = context
        self.plan_job_id = UUID(context.job_id)
        self.user_id = UUID(context.user_id)
        self.catalog: Catalog = stored.catalog
        self.proposed = stored.proposed
        self.version = stored.version
        self.is_proposal = stored.edited is None
        self.saved = resolve_plan(plan, self.catalog)
        self.working: dict[str, Any] = self.saved.model_dump(mode="json")
        self.settings: SettingsButton
        self.launch_all: ui.button
        self.save_state: ui.label
        self.next_runs: dict[str, tuple[ui.label, ui.label, ui.label]] = {}
        self.fields: dict[FieldPath, ui.element] = {}
        self.analysis_sections: dict[int, ui.expansion] = {}
        self.list_text = {name: "\n".join(self.working.get(name) or []) for name in _LIST_FIELDS}
        self.jobs = jobs
        self.inspector: PlanInspector
        self.status_slots: dict[str, ui.element] = {}
        self.problems: tuple[str, list[str]] | None = None
        self.busy = False
        #: Where an action's notices and redraws go, as the run card whose
        #: button started it may be redrawn away while it runs.
        self.anchor: ui.element | None = None

    # ----- form state -----

    def _form_plan(self) -> PlanSpec:
        value = dict(self.working)
        for name in _LIST_FIELDS:
            value[name] = [
                line.strip() for line in self.list_text[name].splitlines() if line.strip()
            ]
        return parse_plan(value)

    def _current_plan(self, *, mark_invalid: bool = False) -> PlanSpec | None:
        try:
            return self._form_plan()
        except LaunchError as error:
            if mark_invalid:
                self._mark_field(error, focus=False)
            return None

    def _draft_changed(self) -> None:
        plan = self._current_plan()
        state = "Saved proposal" if self.is_proposal else "Saved plan"
        self.save_state.set_text(state if plan == self.saved else "Unsaved edits")
        self.inspector.update(
            plan or self.saved, self.jobs, saved=plan == self.saved, invalid=plan is None
        )
        for run in self.working["runs"]:
            key = run["key"]
            heading, summary, previous = self.next_runs[key]
            saved = self.saved.run(key)
            changed = (
                plan.run(key) != saved
                if plan
                else saved is None or run != saved.model_dump(mode="json")
            )
            heading.set_text("Next run · Unsaved edits" if changed else "Next run")
            current = self._run_summary(run)
            summary.set_text(current)
            lines = []
            if changed and saved:
                if (run["title"] or "").strip() != saved.title:
                    lines.append(f"Saved title · {saved.title}")
                before = self._run_summary(saved.model_dump(mode="json"))
                if before != current:
                    lines.append(f"Saved settings · {before}")
            previous.set_text("\n".join(lines))
            previous.set_visibility(bool(lines))
        if not self.launch_all.enabled:
            self.refresh_statuses(validity_only=True)

    def _checked_plan(self) -> PlanSpec | None:
        """The form's plan, or None with its problems shown."""
        try:
            return self._form_plan()
        except LaunchError as error:
            self._show_problems(error)
            ui.notify(str(error), type="warning")
            return None

    def _show_problems(self, error: LaunchError | None) -> None:
        self.problems = (str(error), error.problems) if error is not None else None
        self.render_problems.refresh()
        if error is not None:
            self._mark_field(error, focus=True)

    def _mark_field(self, error: LaunchError, *, focus: bool) -> None:
        if not error.field:
            return
        path = error.field
        if isinstance(path[-1], int):
            path = path[:-1]
        field = self.fields.get(path)
        if isinstance(field, (ui.input, ui.textarea, ui.select, ui.number)):
            field.error = error.field_message or error.problems[0]
        if not focus:
            return
        self.settings.expanded = True
        if len(path) == 4 and path[2] == "analysis_plan":
            if section := self.analysis_sections.get(int(path[1])):
                section.open()
        if field is not None:
            field.run_method("focus")
            # Quasar can focus the input before the expanded form has a layout.
            ui.run_javascript(
                f"requestAnimationFrame(() => getHtmlElement({field.id})"
                "?.scrollIntoView({block: 'center'}))"
            )

    @ui.refreshable_method
    def render_problems(self) -> None:
        if self.problems is None:
            return
        message, details = self.problems
        render_alert_banner(
            title=message,
            message=f"{len(details)} to fix" if details else message,
            severity="warning",
            details=details,
            expansion_title="What to fix",
        )

    async def _owner_still(self) -> bool:
        access = await current_job_access(self.context.job_id, self.context.user_id)
        if access is None or not access.is_owner:
            ui.notify("Only the owner of this plan can change or launch it.", type="warning")
            return False
        return True

    async def _may_start_jobs(self) -> bool:
        user_info = await revalidate_session()
        if user_info is None:
            ui.notify("Authentication required. Please log in again.", type="negative")
            ui.navigate.to("/login")
            return False
        if not user_info["can_start_jobs"]:
            ui.notify("Your account is pending administrator approval.", type="warning")
            return False
        return True

    async def _refused(self, message: str) -> str:
        if not await costs_visible(is_current_user_admin()):
            return hide_cost_amounts(message) or message
        return message

    async def save(self, *, quiet: bool = False) -> datetime | None:
        """Store the form as the owner's plan. Launching first saves, so that a
        run starts from what the owner saw."""
        if not await self._owner_still():
            return None
        try:
            plan = self._form_plan()
            saved_version = await save_plan(
                self.context.job_manager, self.plan_job_id, self.user_id, plan, version=self.version
            )
        except LaunchError as error:
            self._show_problems(error)
            ui.notify(str(error), type="warning")
            return None
        self.version = saved_version
        self.saved = plan
        self.is_proposal = False
        self._show_problems(None)
        await self.render_runs.refresh()
        if not quiet:
            ui.notify("Plan saved", type="positive")
        return saved_version

    async def reset(self) -> None:
        if self.proposed is None or not await self._owner_still():
            return
        try:
            self.version = await save_plan(
                self.context.job_manager, self.plan_job_id, self.user_id, None, version=self.version
            )
        except LaunchError as error:
            ui.notify(str(error), type="warning")
            return
        ui.navigate.to(f"/job/{self.context.job_id}")

    async def _guarded(self, action: Callable[[], Any]) -> None:
        if self.busy:
            return
        self.busy = True
        try:
            with self.anchor or nullcontext():
                await action()
        finally:
            self.busy = False

    async def launch(self, run_key: str) -> None:
        async def go() -> None:
            if not await self._may_start_jobs():
                return
            version = await self.save(quiet=True)
            if version is None:
                return
            try:
                job = await launch_run(
                    self.context.job_manager,
                    self.plan_job_id,
                    self.user_id,
                    run_key,
                    expected_version=version,
                )
            except LaunchError as error:
                ui.notify(await self._refused(str(error)), type="warning")
                return
            ui.notify(f"Launched {job.short_title or run_key}", type="positive")
            await self.reload_jobs()

        await self._guarded(go)

    async def launch_ready(self) -> None:
        async def go() -> None:
            if not await self._may_start_jobs():
                return
            version = await self.save(quiet=True)
            if version is None:
                return
            try:
                batch = await launch_ready_runs(
                    self.context.job_manager,
                    self.plan_job_id,
                    self.user_id,
                    expected_version=version,
                )
            except LaunchError as error:
                ui.notify(await self._refused(str(error)), type="warning")
                return
            if batch.started:
                count = len(batch.started)
                ui.notify(f"Launched {count} run{'' if count == 1 else 's'}", type="positive")
            for key, reason in batch.refused.items():
                ui.notify(f"{key}: {await self._refused(reason)}", type="warning")
            if not batch.started and not batch.refused:
                ui.notify("No run is ready: each one was launched or waits for another.")
            await self.reload_jobs()

        await self._guarded(go)

    def _add(self, run: RunSpec, *, launching: bool = False) -> None:
        self.working["runs"] = [*self.working["runs"], run.model_dump(mode="json")]
        self.render_runs.refresh()
        if not launching:
            ui.notify(f'Added the run "{run.title}". Save the plan to keep it.')

    def remove(self, key: str) -> None:
        self.working["runs"] = [run for run in self.working["runs"] if run["key"] != key]
        for run in self.working["runs"]:
            run["depends_on"] = [needed for needed in run.get("depends_on") or [] if needed != key]
        self.render_runs.refresh()

    def _new_run(
        self,
        agent: str,
        title: str,
        question: str,
        depends_on: list[str],
        *,
        launching: bool = False,
    ) -> RunSpec | None:
        plan = self._current_plan()
        if plan is None:
            ui.notify("Fix the plan's fields before adding a run.", type="warning")
            return None
        try:
            run = draft_run(
                agent=agent,
                title=title.strip(),
                research_question=question.strip(),
                plan=plan,
                catalog=self.catalog,
                jobs=self.jobs,
                depends_on=depends_on,
            )
        except LaunchError as error:
            self._show_problems(error)
            ui.notify(str(error), type="warning")
            return None
        self._add(run, launching=launching)
        return run

    def _change_role(self, run: dict[str, Any], picker: ui.select) -> None:
        if run["agent"] == picker.value:
            return
        agent = self.catalog.agent(picker.value)
        picker.set_value(run["agent"])
        if agent is None:
            return
        allowed = {tool.key for tool in self.catalog.tools}
        tools = [key for key in agent.tools if key in allowed]
        data = agent.needs_data and bool(self.catalog.data_files)
        changes = []
        current = set(run["tools"] or [])
        if added := sorted(set(tools) - current):
            changes.append(f"Add {', '.join(added)}")
        if removed := sorted(current - set(tools)):
            changes.append(f"Remove {', '.join(removed)}")
        if data != bool(run["uses_data"]):
            changes.append("Share uploaded data" if data else "Stop sharing uploaded data")
        if agent.use_hypotheses != bool(run["use_hypotheses"]):
            changes.append(f"Turn hypotheses {'on' if agent.use_hypotheses else 'off'}")

        def apply() -> None:
            run.update(
                agent=agent.key, tools=tools, uses_data=data, use_hypotheses=agent.use_hypotheses
            )
            self.render_runs.refresh()

        if not changes:
            apply()
            return
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-md gap-2"):
            ui.label(f"Switch to {agent.name}?").classes("text-h6")
            ui.label(agent.summary).classes("text-sm text-gray-600")
            for change in changes:
                ui.label(change).classes("font-medium")

            def confirm() -> None:
                dialog.close()
                apply()

            render_dialog_actions(
                on_confirm=confirm, on_cancel=dialog.close, confirm_label="Change role"
            )
        dialog.open()

    def _run_summary(self, run: dict[str, Any]) -> str:
        role = self.catalog.agent(run["agent"])
        parts = [
            run_mode_summary(
                role.name if role else run["agent"],
                run["investigation_mode"],
                run["max_iterations"],
            ),
            "Uploaded data on" if run["uses_data"] else "Uploaded data off",
            "Hypotheses on" if run["use_hypotheses"] else "Hypotheses off",
            f"Optional tools {', '.join(run['tools'] or []) or 'none'}",
        ]
        if skills := run["skills"]:
            parts.append(f"Skills {', '.join(skills)}")
        servers = [
            server.name
            for server in self.catalog.mcp_servers
            if server.attached and server.key in run["mcp_servers"]
        ]
        if servers:
            parts.append(f"MCP · {', '.join(servers)}")
        if needs := run["depends_on"]:
            parts.append(
                f"Builds on {len(needs)} run{'' if len(needs) == 1 else 's'} ({', '.join(needs)})"
            )
        else:
            parts.append("Inputs none")
        return " · ".join(parts)

    async def load_attempt_settings(self, jobs: PlanJobs) -> None:
        self.iteration_limit = (await current_admin_settings()).max_iterations
        self.attempts = await attempt_summaries(jobs, self.user_id)

    async def reload_jobs(self) -> None:
        jobs = await plan_jobs(self.plan_job_id, self.user_id)
        await self.load_attempt_settings(jobs)
        changed = _job_states(jobs) != _job_states(self.jobs)
        self.jobs = jobs
        self.refresh_statuses(validity_only=not changed)

    def refresh_statuses(self, *, validity_only: bool = False) -> None:
        plan = self._current_plan(mark_invalid=True)
        if validity_only and self.launch_all.enabled == (plan is not None):
            return
        self.launch_all.set_enabled(plan is not None)
        for key, slot in self.status_slots.items():
            slot.clear()
            run = plan.run(key) if plan is not None else None
            with slot:
                self._render_status(key, run, plan)
        self.render_summary.refresh()
        self.inspector.update(
            plan or self.saved, self.jobs, saved=plan == self.saved, invalid=plan is None
        )

    # ----- rendering -----

    def _render_status(self, key: str, run: RunSpec | None, plan: PlanSpec | None) -> None:
        run_jobs = self.jobs.of(key)
        state = (
            run_view(run, plan, self.jobs, self.user_id).state
            if run is not None and plan is not None
            else active_run_state(run_jobs)
        )
        with ui.row().classes("w-full items-center gap-3 flex-wrap"):
            if state is None:
                ui.label("Fix the plan's fields to launch this run.").classes(
                    "text-sm text-orange-700"
                )
            elif state.feedback_job_id is not None:
                active = run_jobs.active
                if active is not None and active.owner_id == self.user_id:
                    ui.label(state.label).classes("text-sm font-bold text-orange-800")
                    ui.button("Give feedback", icon="forum").props(
                        f"dense unelevated color=orange href=/job/{state.feedback_job_id} "
                        'target=_blank rel=noopener aria-label="Give feedback (opens in a new tab)"'
                    )
                else:
                    ui.label("Waiting for feedback").classes("text-sm text-gray-700")
            else:
                ui.label(state.label).classes("text-sm text-gray-700")
                ui.button(state.action, on_click=lambda k=key: self.launch(k)).props(
                    "dense unelevated color=primary"
                ).set_enabled(state.can_launch)
            for number, job in enumerate(run_jobs.jobs, start=1):
                _render_job_link(f"Job {number}", job.id, job.status)

    @ui.refreshable_method
    def render_summary(self) -> None:
        plan = self._current_plan()
        self.render_commitment.refresh()
        if plan is None or not plan.runs:
            return
        ui.label(summarize_plan(plan, self.jobs, self.user_id).text).classes(
            "text-sm text-gray-700"
        ).props('data-testid="plan-summary"')

    @ui.refreshable_method
    def render_commitment(self) -> None:
        plan = self._current_plan()
        if plan is not None and (text := plan_commitment(plan, self.jobs).text):
            ui.label(text).classes("text-sm text-gray-700").props('data-testid="plan-commitment"')

    def render_graph(self) -> None:
        self.inspector = PlanInspector(
            self.plan_job_id, self.user_id, agent_names(self.catalog), self._show_run
        )

    def _show_run(self, key: str) -> None:
        if slot := self.status_slots.get(key):
            ui.run_javascript(
                f"const card = getHtmlElement({slot.id})?.closest('[data-run-key]');"
                "card?.scrollIntoView({block:'center'});card?.focus({preventScroll:true})"
            )

    @ui.refreshable_method
    def render_runs(self) -> None:
        self.status_slots = {}
        self.next_runs = {}
        self.fields = {key: field for key, field in self.fields.items() if key[0] != "runs"}
        self.analysis_sections = {}
        plan = self._current_plan()
        self.launch_all.set_enabled(plan is not None)
        self.render_summary()
        runs: list[dict[str, Any]] = self.working["runs"]
        for index, run in enumerate(runs):
            self._render_run(index, run, runs, plan)
        for path, field in self.fields.items():
            if path[0] == "runs" and isinstance(
                field, (ui.input, ui.textarea, ui.select, ui.number, ui.switch, ui.toggle)
            ):
                field.on_value_change(self._draft_changed)
        self._draft_changed()
        if plan is None:
            self._current_plan(mark_invalid=True)

    def _render_run(
        self, index: int, run: dict[str, Any], runs: list[dict[str, Any]], plan: PlanSpec | None
    ) -> None:
        key = run["key"]
        others = {other["key"]: other["title"] for other in runs if other["key"] != key}
        with ui.card().classes("w-full gap-2").props(f'data-run-key="{key}" tabindex="-1"'):
            ui.label().bind_text_from(run, "title").classes(
                "text-subtitle1 font-bold max-w-full break-words"
            )
            with (
                ui.column()
                .classes("w-full gap-0 text-sm")
                .bind_visibility_from(self, "attempts", lambda attempts: key in attempts)
            ):
                ui.label("This attempt").classes("font-bold")
                ui.label().bind_text_from(
                    self, "attempts", lambda attempts: attempts.get(key, "")
                ).classes("max-w-full break-words text-gray-700")
            with ui.column().classes("w-full gap-0 text-sm"):
                heading = ui.label().classes("font-bold")
                summary = ui.label().classes("max-w-full break-words text-blue-800")
                previous = ui.label().classes(
                    "max-w-full break-words whitespace-pre-line text-gray-600"
                )
                self.next_runs[key] = heading, summary, previous
            ui.label().bind_text_from(run, "research_question").classes(
                "text-sm max-w-full break-words"
            ).bind_visibility_from(self.settings, "expanded", value=False)
            with (
                ui.column().classes("w-full gap-2").bind_visibility_from(self.settings, "expanded")
            ):
                ui.label(f"Run {key}").classes("text-xs text-gray-500 font-mono")
                with render_field_row():
                    self.fields["runs", index, "title"] = (
                        ui.input("Title")
                        .bind_value(run, "title")
                        .classes("min-w-0 flex-1")
                        .props("outlined dense")
                    )
                    remove = ui.button(icon="delete", on_click=lambda k=key: self.remove(k)).props(
                        'flat dense round color=negative aria-label="Remove run"'
                    )
                    remove.bind_enabled_from(
                        self, "jobs", lambda jobs: key not in jobs.runs and len(runs) > 1
                    )
                    with remove:
                        hint = (
                            "A plan needs at least one run. Add another before removing this one."
                            if len(runs) == 1
                            else "Remove this run from the plan"
                        )
                        ui.tooltip("").bind_text_from(
                            self,
                            "jobs",
                            lambda jobs: (
                                "A launched run stays in the plan." if key in jobs.runs else hint
                            ),
                        )
                self._render_job_fields(index, run, others)
            ui.separator()
            slot = ui.column().classes("w-full")
            self.status_slots[key] = slot
            with slot:
                self._render_status(key, plan.run(key) if plan is not None else None, plan)

    def _render_job_fields(self, index: int, run: dict[str, Any], others: dict[str, str]) -> None:
        catalog = self.catalog
        agents = {agent.key: agent.name for agent in catalog.agents}
        # OSAI's proposal may name an agent the catalog lacks; saving names the problem.
        agents.setdefault(run["agent"], f"{run['agent']} (not offered here)")
        self.fields["runs", index, "agent"] = (
            ui.select(
                agents,
                label="Agent",
                value=run["agent"],
                on_change=lambda e: self._change_role(run, e.sender),
            )
            .classes("w-full")
            .props("outlined dense")
        )
        self.fields["runs", index, "research_question"] = (
            ui.textarea("Research question")
            .bind_value(run, "research_question")
            .classes("w-full")
            .props("outlined dense autogrow")
        )
        self.fields["runs", index, "objective"] = (
            ui.textarea("What the run hands over")
            .bind_value(run, "objective")
            .classes("w-full")
            .props("outlined dense autogrow")
        )
        with ui.expansion("Analysis plan", icon="fact_check").classes("w-full") as section:
            self.analysis_sections[index] = section
            ui.label(
                "This run was launched, so its analysis plan stays as it was registered."
            ).classes("text-sm text-gray-600").bind_visibility_from(
                self, "jobs", lambda jobs: run["key"] in jobs.runs
            )
            for name, label in ANALYSIS_PLAN_LABELS.items():
                self.fields["runs", index, "analysis_plan", name] = (
                    ui.input(label)
                    .bind_value(run["analysis_plan"], name)
                    .classes("w-full")
                    .props("outlined dense")
                    .bind_enabled_from(self, "jobs", lambda jobs: run["key"] not in jobs.runs)
                )
        if run.get("rationale"):
            ui.label(f"Why: {run['rationale']}").classes("text-sm text-gray-600")
        skills = {
            skill.key: skill.name for skill in catalog.skills if skill.category != WORKFLOW_CATEGORY
        }
        attached = {server.key: server.name for server in catalog.mcp_servers if server.attached}
        with ui.row().classes("w-full gap-4 flex-wrap"):
            self._render_choices(index, run, "skills", "Skills", skills)
            self._render_choices(index, run, "tools", "Tools", [tool.key for tool in catalog.tools])
        with ui.row().classes("w-full gap-4 flex-wrap"):
            self._render_choices(index, run, "mcp_servers", "MCP servers", attached)
            self._render_choices(index, run, "depends_on", "Builds on", others)
        with ui.row().classes("w-full gap-6 items-center flex-wrap"):
            self.fields["runs", index, "max_iterations"] = (
                ui.number("Iterations", min=1, step=1)
                .bind_value(run, "max_iterations")
                .on_value_change(lambda _: self.render_commitment.refresh())
                .classes("w-28")
                .props("outlined dense")
            )
            self.fields["runs", index, "use_hypotheses"] = ui.switch("Hypotheses").bind_value(
                run, "use_hypotheses"
            )
            self.fields["runs", index, "uses_data"] = (
                ui.switch("Uploaded data")
                .bind_value(run, "uses_data")
                .set_enabled(bool(catalog.data_files or run["uses_data"]))
            )
            self.fields["runs", index, "investigation_mode"] = (
                ui.toggle({"autonomous": "Autonomous", "coinvestigate": "Coinvestigate"})
                .bind_value(run, "investigation_mode")
                .props("dense no-caps")
            )

    def _render_choices(
        self,
        index: int,
        run: dict[str, Any],
        field: str,
        label: str,
        options: dict[str, str] | list[str],
    ) -> None:
        # A proposal may contain unavailable recommendations. Keep them separate
        # from selectable grants until the owner explicitly removes them.
        chosen = run[field] or []
        unavailable = [key for key in chosen if key not in options]

        def change() -> None:
            run[field] = [*picker.value, *unavailable]
            if field == "depends_on":
                self.refresh_statuses()

        with ui.column().classes("w-full min-w-0 sm:flex-1 gap-1"):
            picker = (
                ui.select(
                    options,
                    label=label,
                    multiple=True,
                    value=[key for key in chosen if key in options],
                    on_change=change,
                )
                .classes("w-full")
                .props("outlined dense use-chips")
                .set_enabled(bool(options))
            )
            self.fields["runs", index, field] = picker
            if unavailable:
                ui.label(f"Unavailable {label} · {', '.join(unavailable)}").classes(
                    "text-sm text-gray-600"
                )

                def remove_unavailable() -> None:
                    run[field] = picker.value
                    self.render_runs.refresh()

                ui.button("Remove unavailable items", on_click=remove_unavailable).props(
                    "flat dense"
                )

    def render_header(self) -> None:
        w = self.working
        with ui.row().classes("w-full items-center justify-between"):
            ui.label().bind_text_from(w, "title").classes(
                "w-full sm:flex-1 min-w-0 break-words text-h6"
            )
            self.settings = SettingsButton("OSAI settings")
        with (
            ui.column()
            .classes("w-full gap-2")
            .bind_visibility_from(self.settings, "expanded", value=False)
        ):
            ui.label().bind_text_from(w, "research_question").classes("text-body1 font-medium")
            ui.label().bind_text_from(w, "summary").classes("text-sm whitespace-pre-wrap")
            with (
                ui.column()
                .classes("gap-1")
                .bind_visibility_from(self.list_text, "open_questions", bool)
            ):
                ui.label(_LIST_FIELDS["open_questions"]).classes("font-bold")
                ui.label().bind_text_from(self.list_text, "open_questions").classes(
                    "whitespace-pre-wrap"
                )
        with ui.column().classes("w-full gap-2").bind_visibility_from(self.settings, "expanded"):
            self.fields["title",] = (
                ui.input("Plan title")
                .bind_value(w, "title")
                .classes("w-full")
                .props("outlined dense")
            )
            for name, label in (
                ("research_question", "Research question"),
                ("summary", "Approach"),
                ("background", "Background"),
            ):
                self.fields[name,] = (
                    ui.textarea(label)
                    .bind_value(w, name)
                    .classes("w-full")
                    .props("outlined dense autogrow")
                )
            for name, label in _LIST_FIELDS.items():
                self.fields[name,] = (
                    ui.textarea(f"{label} (one per line)")
                    .bind_value(self.list_text, name)
                    .classes("w-full")
                    .props("outlined dense autogrow")
                )

    def render_actions(self) -> None:
        for field in self.fields.values():
            if isinstance(field, (ui.input, ui.textarea)):
                field.on_value_change(self._draft_changed)
        with ui.row().classes("w-full gap-2 text-sm items-center"):
            self.save_state = ui.label().classes("font-bold").props('role="status"')
            ui.label(
                "Launching saves the entire plan first. Existing attempts keep their settings."
            )
            ui.label().bind_text_from(
                self,
                "iteration_limit",
                lambda cap: f"Current limit · {cap} iteration{'' if cap == 1 else 's'} per run",
            ).classes("text-gray-700")
        with ui.row().classes("w-full gap-2 flex-wrap") as self.anchor:
            ui.button("Save plan", icon="save", on_click=lambda: self._guarded(self.save)).props(
                "color=primary"
            )
            self.launch_all = ui.button(
                "Launch all ready runs", icon="play_arrow", on_click=self.launch_ready
            ).props("color=primary outline")
            ui.button("Add run", icon="add", on_click=self._open_add_dialog).props(
                "outline"
            ).bind_visibility_from(self.settings, "expanded")
            ui.button(
                "Combine finished runs", icon="merge", on_click=self._open_combine_dialog
            ).props("outline").bind_visibility_from(self.settings, "expanded")
            if self.proposed is not None:
                ui.button(
                    "Reset to OSAI's proposal",
                    icon="restart_alt",
                    on_click=self._confirm_reset,
                ).props("flat color=grey").bind_visibility_from(self.settings, "expanded")
            with ui.row().classes("items-center gap-4"):
                self.render_commitment()

    def _confirm_reset(self) -> None:
        with ui.dialog() as dialog, ui.card():
            ui.label("Drop your edits and go back to the plan OSAI proposed?")

            async def confirm() -> None:
                dialog.close()
                await self.reset()

            render_dialog_actions(
                on_confirm=confirm,
                on_cancel=dialog.close,
                confirm_label="Reset",
                confirm_props="color=negative",
            )
        dialog.open()

    def _open_add_dialog(self) -> None:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl gap-3"):
            ui.label("Add a run").classes("text-h6")
            choices = {a.key: f"{a.name}: {a.summary}" for a in self.catalog.agents}
            agent = (
                ui.select(
                    choices,
                    label="Agent",
                    value=self.catalog.agents[0].key if self.catalog.agents else None,
                )
                .classes("w-full")
                .props("outlined")
            )
            title = ui.input("Title").classes("w-full").props("outlined")
            question = ui.textarea("Research question").classes("w-full").props("outlined autogrow")

            def add() -> None:
                if self._new_run(str(agent.value), title.value, question.value, []) is not None:
                    dialog.close()

            render_dialog_actions(on_confirm=add, on_cancel=dialog.close, confirm_label="Add")
        dialog.open()

    def _open_combine_dialog(self) -> None:
        plan = self._current_plan()
        finished = finished_runs(plan, self.jobs) if plan is not None else {}
        if len(finished) < 2:
            ui.notify("At least two runs must have finished to combine them.")
            return
        agents = {a.key: a.name for a in self.catalog.agents if a.needs_inputs}
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl gap-3"):
            ui.label("Combine finished runs").classes("text-h6")
            ui.label(
                "A new run reads the reports of the runs you choose and answers one question "
                f"from them. It can build on up to {MAX_DEPENDENCIES} runs."
            ).classes("text-sm text-gray-600")
            chosen = (
                ui.select(
                    finished,
                    label="Runs to combine",
                    multiple=True,
                    value=list(finished)[:MAX_DEPENDENCIES],
                )
                .classes("w-full")
                .props("outlined use-chips")
            )
            agent = (
                ui.select(agents, label="Agent", value=next(iter(agents), None))
                .classes("w-full")
                .props("outlined")
            )
            title = (
                ui.input("Title", value="Synthesis of the finished runs")
                .classes("w-full")
                .props("outlined")
            )
            question = (
                ui.textarea("Research question", value=self.working.get("research_question", ""))
                .classes("w-full")
                .props("outlined autogrow")
            )

            def combine(*, launching: bool = False) -> RunSpec | None:
                picked = list(chosen.value or [])
                if not 2 <= len(picked) <= MAX_DEPENDENCIES:
                    ui.notify(
                        f"Choose from two to {MAX_DEPENDENCIES} runs to combine.", type="warning"
                    )
                    return None
                run = self._new_run(
                    str(agent.value), title.value, question.value, picked, launching=launching
                )
                if run is not None:
                    dialog.close()
                return run

            def add() -> None:
                combine()

            async def combine_and_launch() -> None:
                if (run := combine(launching=True)) is not None:
                    await self.launch(run.key)

            render_dialog_actions(
                on_confirm=combine_and_launch,
                on_cancel=dialog.close,
                confirm_label="Add and launch",
                secondary=("Add the run", add),
            )
        dialog.open()

    async def _poll(self) -> None:
        await self.reload_jobs()

    def start_polling(self) -> ui.timer:
        return session_checked_timer(_RUN_STATUS_POLL_SECONDS, self._poll, self.context.user_id)
