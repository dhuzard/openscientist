"""Owner actions for active discovery runs."""

from collections.abc import Awaitable, Callable
from uuid import UUID

from nicegui import ui

from openscientist.admin_settings import costs_visible, hide_cost_amounts
from openscientist.job.types import JobKind, JobStatus
from openscientist.webapp_components.components.common import render_dialog_actions
from openscientist.webapp_components.pages.job_detail.common import _JobDetailContext
from openscientist.webapp_components.utils.permissions import revalidate_session


def render_run_controls(context: _JobDetailContext) -> None:
    job = context.job_info
    if not context.is_owner or job.kind != JobKind.DISCOVERY or job.early_report_requested:
        return
    running = job.status in {JobStatus.RUNNING, JobStatus.AWAITING_FEEDBACK}
    paused = job.status == JobStatus.PAUSED
    minimum = max(1, job.current_iteration)
    reducible = (
        running or paused or job.status in {JobStatus.PENDING, JobStatus.QUEUED}
    ) and minimum < job.max_iterations
    if not (running or paused or reducible):
        return

    manager = context.job_manager
    job_id = context.job_id
    owner = UUID(context.user_id)

    async def apply(action: Callable[[], Awaitable[object]], *, starts_work: bool = False) -> None:
        user = await revalidate_session()
        if user is None or user["user_id"] != context.user_id:
            ui.notify("Your session changed. Please sign in again.", type="warning")
            return
        if starts_work and not user["can_start_jobs"]:
            ui.notify("Your account cannot start jobs.", type="warning")
            return
        try:
            # The manager rechecks ownership and state when it applies the change.
            await action()
        except ValueError as exc:
            reason = str(exc)
            if not await costs_visible(user["is_admin"]):
                reason = hide_cost_amounts(reason) or reason
            ui.notify(reason, type="warning")
            return
        ui.navigate.to(f"/job/{job_id}")

    def reduce_dialog() -> None:
        with ui.dialog() as dialog, ui.card():
            ui.label("Reduce iteration limit").classes("text-lg font-bold")
            limit = ui.number(
                "New maximum iterations",
                min=minimum,
                max=job.max_iterations - 1,
                step=1,
                value=job.max_iterations - 1,
            )

            async def submit() -> None:
                value = limit.value
                if (
                    value is None
                    or not float(value).is_integer()
                    or not minimum <= value < job.max_iterations
                ):
                    ui.notify(
                        f"Enter a whole number from {minimum} to {job.max_iterations - 1}.",
                        type="warning",
                    )
                    return
                dialog.close()
                await apply(lambda: manager.update_iteration_limit(job_id, int(value), owner))

            render_dialog_actions(
                on_confirm=submit, on_cancel=dialog.close, confirm_label="Apply limit"
            )
        dialog.open()

    def report_dialog() -> None:
        with ui.dialog() as dialog, ui.card():
            ui.label("Stop discovery and write a report?").classes("text-lg font-bold")
            ui.label("The report uses saved evidence. Work still in the current turn may be lost.")

            async def submit() -> None:
                dialog.close()
                await apply(
                    lambda: manager.stop_and_generate_report(job_id, owner), starts_work=True
                )

            render_dialog_actions(
                on_confirm=submit, on_cancel=dialog.close, confirm_label="Start report"
            )
        dialog.open()

    with ui.row().classes("items-center flex-wrap gap-2"):
        if running:
            ui.button(
                "Pause",
                icon="pause",
                on_click=lambda: apply(lambda: manager.pause_job(job_id, owner)),
            ).props("outline").tooltip(
                "Stops this turn. Resuming repeats the unfinished iteration."
            )
        if paused:
            ui.button(
                "Resume",
                icon="play_arrow",
                on_click=lambda: apply(lambda: manager.resume_job(job_id, owner), starts_work=True),
            )
        if reducible:
            ui.button("Reduce iterations", icon="tune", on_click=reduce_dialog).props("outline")
        if running or paused:
            ui.button("Stop and report", icon="summarize", on_click=report_dialog).props("outline")
