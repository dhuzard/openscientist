"""Interactive dependency map of an owner's plan."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from uuid import UUID

from nicegui import ui
from nicegui.events import GenericEventArguments, MermaidNodeClickEventArguments
from sqlalchemy import func, select

from openscientist.database.models import Job
from openscientist.database.models.analysis_log import AnalysisLog, AnalysisLogOutput
from openscientist.database.models.finding import Finding
from openscientist.database.session import thread_safe_user_session
from openscientist.osai.launch import PlanJobs, RunView, run_view
from openscientist.osai.plan import PlanSpec, excerpt
from openscientist.webapp_components.components.common import render_field_row
from openscientist.webapp_components.pages.job_detail.plan_graph import (
    build_plan_graph,
    render_run_evidence,
    run_statuses,
)
from openscientist.webapp_components.utils.client_guard import in_page_client
from openscientist.webapp_components.utils.permissions import current_job_access

_STYLES = """
.os-run-map {border:1px solid #d5e0eb; border-radius:12px; overflow:hidden}
.os-run-map .map-layout {display:grid; grid-template-columns:minmax(0, 1fr) minmax(310px, 32%)}
.os-run-map .map-canvas {overflow:auto; max-height:26rem; min-height:13rem;
    background:radial-gradient(#d5dfeb .8px, transparent .9px) 0 0/16px 16px #f7fafc}
.os-run-map .map-canvas svg {display:block; margin:auto; max-width:100% !important}
.os-run-map g.node rect {rx:9px; ry:9px}
.os-run-map g.node:hover rect {stroke-width:3px !important}
.os-run-map .map-panel {border-left:1px solid #d5e0eb; overflow-wrap:anywhere}
.os-run-map .map-panel a {color:#18598b; text-underline-offset:3px}
.os-run-map [data-step] .q-btn__content {text-align:left; justify-content:start; overflow-wrap:anywhere}
.os-run-map [data-step][aria-pressed=true] {background:#e5f1ff; box-shadow:inset 3px 0 #195fab}
.os-run-map button.text-primary {color:#18598b !important}
.os-run-map .q-btn-toggle button {padding:6px 12px}
.os-run-map button:focus-visible {outline:2px solid #18598b; outline-offset:-2px}
@media (max-width: 860px) {
    .os-run-map .map-layout {grid-template-columns: minmax(0, 1fr)}
    .os-run-map .map-panel {border:0; border-top:1px solid #d5e0eb}
    .os-run-map .map-canvas {max-height:21rem; min-height:0}
}
"""


class PlanInspector:
    def __init__(
        self,
        plan_id: UUID,
        owner_id: UUID,
        names: Mapping[str, str],
        show_run: Callable[[str], None],
    ) -> None:
        self.plan_id = plan_id
        self.owner_id = owner_id
        self.names = names
        self.show_run = show_run
        self.selected = ""
        self.draft_selection: str | None = None
        self.attempt: tuple[str, UUID | None] | None = None
        self.plan: PlanSpec
        self.statuses: dict[str, str | None]
        self.vertical = False
        self.buttons: dict[str, ui.button] = {}
        self.views: dict[str, RunView] = {}
        self.zoom = 100
        ui.add_css(_STYLES)
        with ui.column().classes("os-run-map w-full min-w-0 gap-0"):
            with ui.row().classes("w-full items-center gap-3 p-3"):
                self.mode = ui.toggle(["Graph", "List"], value="Graph", on_change=self._mode).props(
                    'no-caps unelevated dense toggle-color=blue-9 aria-label="Run view"'
                )
                with render_field_row().style("width:min(100%, 16rem)"):
                    self.search = (
                        ui.input("Find a run", on_change=self._search)
                        .props("outlined dense clearable")
                        .classes("w-full")
                    )
                    self.search.on("keydown.enter", self._first_match)
                with ui.row().classes("items-center gap-1") as self.controls:
                    self.minus = ui.button(icon="remove", on_click=lambda: self._zoom(-25)).props(
                        'flat round dense aria-label="Zoom out"'
                    )
                    self.fit = ui.button("Fit", on_click=lambda: self._zoom(0)).props(
                        'flat dense no-caps aria-label="Fit graph"'
                    )
                    self.plus = ui.button(icon="add", on_click=lambda: self._zoom(25)).props(
                        'flat round dense aria-label="Zoom in"'
                    )
                self.caption = ui.label().classes("text-xs text-gray-600")
            ui.separator()
            with ui.element("div").classes("map-layout w-full"):
                with ui.element("div").classes("min-w-0"):
                    ui.element("q-resize-observer").on("resize", self._resize, ["width"])
                    with ui.column().classes("map-canvas w-full p-3 no-wrap") as self.canvas:
                        self.graph = (
                            ui.mermaid("flowchart LR", on_node_click=self._on_node)
                            .classes("w-full my-auto shrink-0")
                            .props(
                                'data-testid="plan-graph" aria-label="Dependencies. Use List to select a run by keyboard."'
                            )
                        )
                    with ui.column().classes("w-full p-2 gap-1") as self.list_box:
                        self.steps = ui.column().classes("w-full gap-1")
                        self.empty = ui.label("No matching runs").classes("p-2")
                with (
                    ui.column()
                    .classes("map-panel min-w-0 p-4 gap-2 text-sm")
                    .props(
                        'data-testid="run-inspector" role=region aria-label="Selected run" aria-live=polite'
                    )
                ):
                    self.details = ui.column().classes("w-full gap-2")
                    self.actions = ui.column().classes("w-full gap-2")
        self._mode()

    def update(self, plan: PlanSpec, jobs: PlanJobs, *, saved: bool, invalid: bool) -> None:
        self.caption.set_text(
            "Showing the saved plan while you correct the draft."
            if invalid
            else "Saved plan"
            if saved
            else "Unsaved plan"
        )
        views = {run.key: run_view(run, plan, jobs, self.owner_id) for run in plan.runs}
        statuses = run_statuses(plan, jobs)
        if self.views and self.views == views and self.plan == plan and self.statuses == statuses:
            return
        self.plan = plan
        self.views = views
        self.statuses = statuses
        if list(self.buttons) != list(self.views):
            self.steps.clear()
            self.buttons.clear()
            with self.steps:
                for key in self.views:
                    button = ui.button(on_click=lambda k=key: self._select(k)).classes("w-full")
                    button.props("flat no-caps")
                    button.props["data-step"] = key
                    self.buttons[key] = button
        for run in plan.runs:
            role = self.names.get(run.agent, run.agent)
            status = self.views[run.key].state
            self.buttons[run.key].set_text(f"{run.title} · {role} · {status.label}")
        self._filter()
        key = self.selected
        if not invalid and self.draft_selection:
            key = self.draft_selection
            self.draft_selection = None
        if key not in self.views:
            if invalid and key:
                self.draft_selection = key
            key = next(
                (k for k, view in self.views.items() if view.state.feedback_job_id),
                plan.runs[0].key,
            )
        self._select(key, refresh=True)

    def _mode(self) -> None:
        graph = self.mode.value == "Graph"
        self.canvas.set_visibility(graph)
        self.controls.set_visibility(graph)
        self.list_box.set_visibility(not graph)

    def _resize(self, event: GenericEventArguments) -> None:
        width = event.args["width"]
        if width and self.views and self.vertical != (width < 560):
            self.vertical = width < 560
            self._draw()

    def _filter(self) -> None:
        term = (self.search.value or "").strip().casefold()
        for key, button in self.buttons.items():
            button.set_visibility(term in f"{key} {button.text}".casefold())
        self.empty.set_visibility(not any(b.visible for b in self.buttons.values()))

    def _search(self) -> None:
        self._filter()
        if self.search.value:
            self.mode.set_value("List")

    def _first_match(self) -> None:
        if key := next((k for k, b in self.buttons.items() if b.visible), None):
            self._select(key)

    def _zoom(self, change: int) -> None:
        self.zoom = max(50, min(300, self.zoom + change)) if change else 100
        self.graph.style(f"width:{self.zoom}%")
        self.fit.set_text("Fit" if self.zoom == 100 else f"{self.zoom}%")
        self.minus.set_enabled(self.zoom > 50)
        self.plus.set_enabled(self.zoom < 300)

    def _on_node(self, event: MermaidNodeClickEventArguments) -> None:
        for i, key in enumerate(self.views):
            if event.node_id == f"n{i}":
                self._select(key)
                return

    def _draw(self) -> None:
        self.graph.content = build_plan_graph(
            self.plan,
            self.names,
            self.statuses,
            views=self.views,
            selected=self.selected,
            vertical=self.vertical,
        )

    def _select(self, key: str, *, refresh: bool = False) -> None:
        if key not in self.views or (run := self.plan.run(key)) is None:
            return
        if not refresh:
            self.draft_selection = None
        self.selected = key
        for k, button in self.buttons.items():
            button.props["aria-pressed"] = "true" if key == k else "false"
        self._draw()
        view = self.views[key]
        self.details.clear()
        with self.details:
            ui.label(self.names.get(run.agent, run.agent)).classes("font-medium text-blue-800")
            ui.label(run.title).classes("text-lg font-bold leading-tight")
            render_run_evidence(self.plan, view)
            if run.depends_on and len(view.eligible) != len(run.depends_on):
                titles = [r.title for r in self.plan.runs if r.key in run.depends_on]
                ui.label("Planned inputs · " + ", ".join(titles)).classes("text-gray-700")
            if run.objective:
                ui.label(f"Expected output · {excerpt(run.objective, 160)}").classes(
                    "text-gray-700"
                )
            ui.separator()
            if job_id := view.state.feedback_job_id:
                ui.link("Respond to the agent ↗", f"/job/{job_id}", new_tab=True).classes(
                    "font-bold"
                )
        attempt = (key, view.latest.job_id if view.latest else None)
        if self.attempt == attempt:
            return
        self.attempt = attempt
        self.actions.clear()
        with self.actions:
            activity: ui.column
            with ui.row().classes("items-center gap-2"):
                ui.button("Show run", on_click=lambda: self.show_run(key)).props(
                    "outline dense no-caps"
                )
                if latest := view.latest:
                    ui.button(
                        "Inspect activity", on_click=lambda: self._inspect(latest.job_id, activity)
                    ).props("flat no-caps dense")
                    ui.link("Research Log ↗", f"/job/{latest.job_id}?tab=log", new_tab=True)
            activity = ui.column().classes("w-full gap-1")

    @in_page_client
    async def _inspect(self, job_id: UUID, slot: ui.column) -> None:
        if slot.is_deleted:
            return
        slot.clear()
        access = await current_job_access(str(self.plan_id), str(self.owner_id))
        if not access or not access.is_owner:
            ui.notify("Refresh the page to check access.", type="warning")
            return
        async with thread_safe_user_session(self.owner_id) as session:
            owned = select(Job.id).where(
                Job.id == job_id, Job.parent_job_id == self.plan_id, Job.owner_id == self.owner_id
            )
            if await session.scalar(owned) is None:
                ui.notify("Activity is no longer available.", type="warning")
                return
            action = (
                await session.execute(
                    select(
                        AnalysisLog.id,
                        AnalysisLog.iteration,
                        AnalysisLog.step_number,
                        func.left(AnalysisLog.description, 241),
                        AnalysisLog.success,
                        func.left(AnalysisLogOutput.output, 321),
                    )
                    .outerjoin(
                        AnalysisLogOutput, AnalysisLogOutput.analysis_log_id == AnalysisLog.id
                    )
                    .where(AnalysisLog.job_id.in_(owned))
                    .order_by(AnalysisLog.created_at.desc(), AnalysisLog.id.desc())
                    .limit(1)
                )
            ).first()
            finding = (
                await session.execute(
                    select(Finding.id, Finding.iteration, func.left(Finding.text, 241))
                    .where(Finding.job_id.in_(owned))
                    .order_by(Finding.created_at.desc(), Finding.id.desc())
                    .limit(1)
                )
            ).first()
        if slot.is_deleted:
            return
        slot.clear()
        with slot:
            if action:
                log_id, iteration, step, description, success, output = action
                label = f"Last action · Iteration {iteration} · Step {step}"
                ui.label(label if success else f"{label} · Failed").classes("font-bold").props(
                    f"data-action-id={log_id}"
                )
                ui.label(excerpt(description, 240))
                if output:
                    ui.label(excerpt(output, 320)).classes(
                        "font-mono text-xs bg-gray-100 p-2 max-w-full"
                    )
            if finding:
                finding_id, iteration, text = finding
                ui.label(f"Latest finding · Iteration {iteration}").classes("font-bold").props(
                    f"data-finding-id={finding_id}"
                )
                ui.label(excerpt(text, 240))
            if not action and not finding:
                ui.label("No activity recorded yet.")
