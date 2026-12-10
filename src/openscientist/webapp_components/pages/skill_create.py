"""Interactive, human-reviewed authoring and export of a single SKILL.md."""

from __future__ import annotations

from dataclasses import asdict
from uuid import UUID

from nicegui import ui

from openscientist.auth import get_current_user_id, require_auth
from openscientist.exceptions import BudgetExceededError, IterationLimitError
from openscientist.job.repository import get_job
from openscientist.job.types import JobStatus
from openscientist.skill_authoring import (
    SkillAuthoringBrief,
    SkillDraftRequest,
    SkillValidationFinding,
    starter_skill_markdown,
    validate_skill_markdown,
)
from openscientist.skill_draft_job import load_draft, start_draft
from openscientist.webapp_components.components.agent_markdown import render_agent_markdown
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.utils.client_guard import session_checked_timer
from openscientist.webapp_components.utils.permissions import revalidate_session


def _brief_ready(brief: dict[str, str]) -> bool:
    return bool(brief.get("purpose", "").strip() and brief.get("triggers", "").strip())


def _can_export(
    brief: dict[str, str], findings: tuple[SkillValidationFinding, ...], *, accepted: bool
) -> bool:
    return accepted and _brief_ready(brief) and not any(f.severity == "error" for f in findings)


@ui.page("/skills/create")
@require_auth
async def skill_create_page(draft_job: str | None = None) -> None:
    from openscientist.web_app import get_job_manager

    ui.page_title("Skill Creator - OpenScientist")
    render_navigator(active_page="skills")
    owner = UUID(get_current_user_id())
    brief = SkillAuthoringBrief("", "")
    draft = starter_skill_markdown()
    message = ""
    if draft_job is not None:
        try:
            brief, result = await load_draft(get_job_manager().jobs_dir, UUID(draft_job), owner)
            draft = result.draft_markdown
            message = "\n".join([result.assistant_message, *result.questions])
        except (ValueError, KeyError, TypeError):
            ui.label("The completed draft is unavailable.").classes("text-negative")
            return

    # Store the reviewed snapshot. Changing either the text or the brief
    # requires a new acceptance before the current content can be exported.
    accepted: SkillDraftRequest | None = None

    with ui.column().classes("w-full max-w-4xl mx-auto gap-4"):
        ui.label("Skill Creator").classes("text-h4")
        ui.label("Describe when the skill applies. Review the draft, then export SKILL.md.")
        fields: dict[str, ui.input | ui.textarea] = {}
        labels = {
            "purpose": "Purpose",
            "triggers": "When to use it and when to stop",
            "inputs": "Required inputs",
            "workflow": "Workflow",
            "outputs": "Expected outputs",
            "guardrails": "Human checkpoints",
            "examples": "Examples",
            "proposed_name": "Skill name",
            "category": "Category",
        }
        with ui.grid(columns=2).classes("w-full"):
            for key, value in asdict(brief).items():
                fields[key] = ui.input(labels[key], value=value).props("outlined").classes("w-full")
        editor = ui.textarea("Editable SKILL.md", value=draft).props("outlined").classes("w-full")
        editor.props("input-style='min-height: 22rem'")
        feedback = ui.textarea("Feedback for the next revision").props("outlined").classes("w-full")
        response = ui.label(message).classes("whitespace-pre-line")

        def current() -> SkillDraftRequest:
            values = {key: str(field.value or "").strip() for key, field in fields.items()}
            return SkillDraftRequest(SkillAuthoringBrief(**values), str(editor.value or ""))

        @ui.refreshable
        def review() -> None:
            content = str(editor.value or "")
            for item in validate_skill_markdown(content):
                ui.label(f"{item.severity.capitalize()}: {item.message}")
            with ui.expansion("Preview").classes("w-full"):
                render_agent_markdown(content)

        async def same_author() -> bool:
            user = await revalidate_session()
            if user is not None and user["user_id"] == str(owner):
                return True
            ui.notify("Your session changed. Please sign in again.", type="warning")
            return False

        async def accept() -> None:
            nonlocal accepted
            request = current()
            if not await same_author():
                return
            if current() != request:
                ui.notify("The draft changed. Review it before accepting.")
                return
            if not _can_export(
                asdict(request.brief), validate_skill_markdown(request.current_draft), accepted=True
            ):
                ui.notify("Complete the purpose and triggers and fix the draft errors.")
                review.refresh()
                return
            accepted = request
            ui.notify("Draft accepted for export.")

        async def export() -> None:
            if not await same_author():
                return
            request = current()
            if accepted != request:
                ui.notify("Review and accept the current draft first.")
                return
            ui.download(request.current_draft.encode(), filename="SKILL.md")

        def invalidate() -> None:
            nonlocal accepted
            accepted = None

        for field in [*fields.values(), editor]:
            field.on_value_change(invalidate)

        busy = False

        async def generate() -> None:
            nonlocal busy
            if busy:
                return
            snapshot = current()
            if not _brief_ready(asdict(snapshot.brief)):
                ui.notify("Add a purpose and triggers before generating.")
                return
            busy = True
            generate_button.disable()
            try:
                user = await revalidate_session()
                if not user or user["user_id"] != str(owner) or not user["can_start_jobs"]:
                    ui.notify(
                        "You need a current session and permission to start jobs.", type="warning"
                    )
                    return
                manager = get_job_manager()
                job_id = await start_draft(
                    manager,
                    owner,
                    SkillDraftRequest(
                        snapshot.brief,
                        snapshot.current_draft,
                        str(feedback.value or ""),
                    ),
                )
            except (BudgetExceededError, IterationLimitError):
                ui.notify(
                    "The job budget or iteration limit prevents starting a draft.", type="warning"
                )
                return
            except ValueError:
                ui.notify("Cannot start the draft. Check the brief and draft size.", type="warning")
                return
            finally:
                busy = False
                generate_button.enable()

            generate_button.disable()
            busy = True
            link = ui.link("Open draft job", f"/job/{job_id}")

            async def poll() -> None:
                nonlocal busy
                job = await get_job(job_id, user_id=owner)
                if job and job.status in {JobStatus.QUEUED, JobStatus.PENDING, JobStatus.RUNNING}:
                    return
                timer.deactivate()
                busy = False
                generate_button.enable()
                if not job or job.status != JobStatus.COMPLETED:
                    ui.notify("The draft job ended without a new draft.", type="warning")
                    return
                link.set_text("Review the generated draft")
                link.props(f'href="/skills/create?draft_job={job_id}"')
                if current() != snapshot:
                    ui.notify(
                        "You edited this draft while the model worked. Open the generated draft separately."
                    )
                    return
                try:
                    _, result = await load_draft(manager.jobs_dir, UUID(job_id), owner)
                except (ValueError, KeyError, TypeError):
                    ui.notify("The generated draft is unavailable.", type="warning")
                    return
                invalidate()
                editor.set_value(result.draft_markdown)
                response.set_text("\n".join([result.assistant_message, *result.questions]))
                review.refresh()

            timer = session_checked_timer(2.0, poll, str(owner))

        with ui.row():
            generate_button = ui.button("Generate with AI", on_click=generate)
            ui.button("Run checks", on_click=review.refresh)
        review()
        with ui.row():
            ui.button("Accept this draft", on_click=accept)
            ui.button("Download SKILL.md", on_click=export)
