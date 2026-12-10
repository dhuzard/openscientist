"""Navigate from Skills, approve a draft, and download the exact reviewed bytes."""

import json
from functools import partial
from uuid import UUID

import pytest
from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import delete, insert, update
from sqlalchemy.ext.asyncio import AsyncEngine

from openscientist.database.models import Job, JobShare, Session
from openscientist.skill_authoring import SkillAuthoringBrief, SkillDraftRequest
from openscientist.skill_draft_job import start_draft
from openscientist.webapp_components.pages.skill_create import skill_create_page
from openscientist.webapp_components.pages.skills_list import skills_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage
from tests.webapp.test_osai_pages import PlanPage, _open, _texts, plan_page

__all__ = ["plan_page"]


@pytest.mark.asyncio
async def test_create_review_and_download_only_the_accepted_skill(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=lambda: None) as browser:
        # The test browser runs its own NiceGUI app with an empty route table.
        @ui.page("/skills")
        async def list_skills() -> None:
            await skills_page()

        @ui.page("/skills/create")
        async def create_skill() -> None:
            await skill_create_page()

        browser.http_client.cookies.set("session_token", plan_page.owner.token)
        await browser.open("/skills")
        browser.find(kind=ui.button, content="Create skill").click()
        await browser.should_see("Editable SKILL.md", retries=50)
        browser.find(kind=ui.input, content="Purpose").type("Review a measurement table")
        browser.find(kind=ui.input, content="When to use it and when to stop").type(
            "Apply to tables with observations"
        )
        [editor] = browser.find(kind=ui.textarea, content="Editable SKILL.md").elements
        draft = editor.value.replace("draft-skill", "measurement-checks").replace(
            "Describe what this skill does and when OpenScientist should use it.",
            "Check measurement tables when a study supplies observations and units.",
        )
        assert browser.client is not None
        with browser.client:
            editor.set_value(draft)
        browser.find(kind=ui.button, content="Download SKILL.md").click()
        await browser.should_see("Review and accept the current draft first.")
        assert not browser.download.http_responses
        browser.find(kind=ui.button, content="Accept this draft").click()
        await browser.should_see("Draft accepted for export.")
        browser.find(kind=ui.button, content="Download SKILL.md").click()
        downloaded = await browser.download.next(timeout=5)
        assert downloaded.content == draft.encode()
        browser.notify.messages.clear()

        browser.find(kind=ui.input, content="Purpose").type(" with two groups")
        browser.find(kind=ui.button, content="Download SKILL.md").click()
        await browser.should_see("Review and accept the current draft first.")
        assert len(browser.download.http_responses) == 1
        browser.notify.messages.clear()
        browser.find(kind=ui.button, content="Accept this draft").click()
        await browser.should_see("Draft accepted for export.")
        async with test_engine.begin() as conn:
            await conn.execute(delete(Session).where(Session.user_id == plan_page.owner.user.id))
        browser.find(kind=ui.button, content="Download SKILL.md").click()
        await browser.should_see("Your session changed. Please sign in again.", retries=20)
        assert len(browser.download.http_responses) == 1


@pytest.mark.asyncio
async def test_only_the_owner_can_reopen_a_completed_draft_from_its_job(
    database: Forwarder, plan_page: PlanPage, served_page: ServedPage, test_engine: AsyncEngine
) -> None:
    job_id = await start_draft(
        plan_page.manager,
        plan_page.owner.user.id,
        SkillDraftRequest(SkillAuthoringBrief("Audit the run units", "Use with assay tables")),
    )
    generated = "# Review model output for this draft"
    (plan_page.manager.jobs_dir / job_id / "inputs" / "skill-draft-result.json").write_text(
        json.dumps(
            {"draft_markdown": generated, "questions": [], "assistant_message": "Draft generated"}
        )
    )
    async with test_engine.begin() as conn:
        await conn.execute(
            update(Job).where(Job.id == UUID(job_id)).values(status="completed", is_public=True)
        )
        await conn.execute(
            insert(JobShare).values(
                job_id=UUID(job_id),
                shared_with_user_id=plan_page.reader.user.id,
                permission_level="edit",
            )
        )
    for viewer in (plan_page.owner, plan_page.reader, plan_page.stranger):
        detail = await _open(served_page, viewer, UUID(job_id))
        links = [
            e
            for e in detail.elements.values()
            if isinstance(e, ui.link) and e.text == "Review in Skill Creator"
        ]
        editor, _ = await served_page(
            viewer.token, partial(skill_create_page, draft_job=job_id), lambda _: None
        )
        if viewer == plan_page.owner:
            assert (
                len(links) == 1 and links[0].props["href"] == f"/skills/create?draft_job={job_id}"
            )
            assert any(
                isinstance(e, ui.textarea) and e.value == generated
                for e in editor.elements.values()
            )
        else:
            assert not links
            assert "The completed draft is unavailable." in _texts(editor)
            assert not any(isinstance(e, ui.textarea) for e in editor.elements.values())
