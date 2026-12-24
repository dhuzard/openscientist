"""A plan's dependency graph and the reports each run builds on."""

from __future__ import annotations

import re
from collections.abc import Mapping

from nicegui import ui

from openscientist.job.types import JobStatus
from openscientist.osai.launch import PlanJobs, RunView
from openscientist.osai.plan import PlanSpec
from openscientist.webapp_components.components.common import STATUS_COLORS

#: Fill, stroke and text colours of each Quasar colour name STATUS_COLORS uses.
_PALETTE = {
    "gray": ("#9e9e9e", "#616161", "#ffffff"),
    "blue": ("#1976d2", "#0d47a1", "#ffffff"),
    "teal": ("#009688", "#00695c", "#ffffff"),
    "green": ("#21ba45", "#1b8c36", "#ffffff"),
    "red": ("#c10015", "#8a000f", "#ffffff"),
    "orange": ("#f2c037", "#b8860b", "#000000"),
}
#: A run that was never launched.
_NOT_LAUNCHED = ("#f5f5f5", "#bdbdbd", "#424242")
_MAX_LABEL = 50
# Titles are user and model text, so a label keeps only letters, digits, spaces
# and a little punctuation. Quotes, brackets, angle brackets, ``#``, ``%``, ``|``,
# ``&``, backticks and backslashes are what Mermaid or its HTML labels act on.
_UNSAFE = re.compile(r"[^\w .,:;/+\-?!]")


def _label(text: str) -> str:
    cleaned = " ".join(_UNSAFE.sub(" ", text).split())
    return cleaned if len(cleaned) <= _MAX_LABEL else cleaned[: _MAX_LABEL - 1].rstrip() + "…"


def _colors(status: str | None) -> tuple[str, str, str]:
    if status is None:
        return _NOT_LAUNCHED
    try:
        name = STATUS_COLORS.get(JobStatus(status), "gray")
    except ValueError:
        name = "gray"
    return _PALETTE.get(name, _PALETTE["gray"])


def run_statuses(plan: PlanSpec, jobs: PlanJobs) -> dict[str, str | None]:
    """The status of each run's latest job, None for a run never launched."""
    return {
        run.key: latest.status if (latest := jobs.of(run.key).latest) is not None else None
        for run in plan.runs
    }


def build_plan_graph(
    plan: PlanSpec,
    agent_names: Mapping[str, str],
    statuses: Mapping[str, str | None],
    *,
    views: Mapping[str, RunView] | None = None,
    selected: str | None = None,
    vertical: bool = False,
) -> str:
    """Runs as nodes and ``depends_on`` as edges, from the run a run builds on
    to the run. Node ids are numbers, so no user text reaches the syntax."""
    ids: dict[str, str] = {}
    lines = ["flowchart TB" if vertical else "flowchart LR"]
    styles: list[str] = []
    for run in plan.runs:
        ids[run.key] = node = f"n{len(ids)}"
        title = _label(run.title) or run.key
        agent = _label(agent_names.get(run.agent, run.agent))
        label = f"{title}<br/>{agent}"
        fill, stroke, text = _colors(statuses.get(run.key))
        if views and run.key in views:
            state = views[run.key].state
            kind = state.kind
            if state.feedback_job_id is not None:
                kind = "needs feedback"
            elif kind == "under way" and (status := statuses.get(run.key)):
                kind = status.replace("_", " ")
            if kind == "failed" and statuses.get(run.key) == JobStatus.CANCELLED:
                kind = "cancelled"
            label += f"<br/>{_label(kind.capitalize())}"
            if kind in {"failed", "blocked", "cancelled"}:
                fill, stroke, text = "#fff1ee", "#d47b6a", "#8a2c20"
            elif kind in {"waiting", "needs feedback", "awaiting feedback"}:
                fill, stroke, text = "#fff8e1", "#dbab43", "#754a06"
            elif kind in {"finished", "ready"}:
                fill, stroke, text = "#edfaf5", "#55af95", "#105c4e"
            else:
                fill, stroke, text = "#eff6ff", "#83a8db", "#194b82"
        lines.append(f'    {node}["{label}"]')
        weight = 1
        if selected == run.key:
            weight, stroke = 3, "#195fab"
        styles.append(
            f"    style {node} fill:{fill},stroke:{stroke},color:{text},stroke-width:{weight}px"
        )
    for run in plan.runs:
        lines.extend(
            f"    {ids[needed]} --> {ids[run.key]}" for needed in run.depends_on if needed in ids
        )
    return "\n".join([*lines, *styles])


def render_run_evidence(plan: PlanSpec, view: RunView) -> None:
    with ui.row().classes("items-center gap-2"):
        if latest := view.latest:
            ui.label(f"Latest attempt {latest.number} · {latest.status.replace('_', ' ')}")
        if not latest or view.state.kind != "under way" or view.state.feedback_job_id:
            ui.label("Ready to run again" if latest and view.state.can_launch else view.state.label)
    for label, inputs in (("Delivered report", view.delivered), ("Eligible report", view.eligible)):
        for attempt in inputs:
            if label == "Eligible report" and attempt in view.delivered:
                continue
            source = plan.run(attempt.run_key)
            title = source.title if source is not None else attempt.run_key
            text = f"{label} · {title} · attempt {attempt.number}"
            link = ui.link(text, f"/job/{attempt.job_id}?tab=log", new_tab=True).classes(
                "max-w-full break-words"
            )
            link.props["aria-label"] = f"{text} · Research Log (opens in a new tab)"
            if label == "Delivered report" and attempt in view.eligible:
                link.set_text(f"{text} · still eligible")


def render_plan_graph(plan: PlanSpec, agent_names: Mapping[str, str], jobs: PlanJobs) -> None:
    source = build_plan_graph(plan, agent_names, run_statuses(plan, jobs))
    ui.mermaid(source).classes("w-full").props('data-testid="plan-graph"')
