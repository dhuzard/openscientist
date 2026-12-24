"""Developer details in the owner's OSAI settings."""

# The imported plan_page fixture is injected by pytest.
# ruff: noqa: F811

from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Job, Session
from tests.db_outage import Forwarder
from tests.webapp.test_osai_pages import PlanPage, _detail_page, plan_page  # noqa: F401


async def test_attempts_link_to_their_own_log_and_keep_the_draft(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine
) -> None:
    page = plan_page
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        retry = Job(
            owner_id=page.owner.user.id,
            parent_job_id=page.plan_job.id,
            research_question="Private question for the retry",
            brief=page.run_job.brief,
            status="failed",
            error_message="Private error details",
        )
        private = Job(
            owner_id=page.reader.user.id,
            parent_job_id=page.plan_job.id,
            research_question="A different owner's job",
            brief=page.run_job.brief,
            status="completed",
        )
        db.add_all([retry, private])
        await db.commit()
    async with user_simulation(root=_detail_page(page.owner, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.owner.token)
        await browser.open("/")
        await browser.should_not_see(kind=ui.button, content="Developer details")
        browser.find("OSAI settings").click()
        await browser.should_see(kind=ui.button, content="Developer details")
        with browser:
            limit = min(browser.find(ui.number).elements, key=lambda field: field.id)
            limit.set_value(4)
        browser.find(kind=ui.button, content="Developer details").click()
        await browser.should_see(f"Plan job {page.plan_job.id}", retries=30)
        await browser.should_see("Attempt 1")
        await browser.should_see("Attempt 2")
        await browser.should_not_see("Attempt 3")
        await browser.should_not_see(str(private.id))
        await browser.should_see("Draft · max_iterations · 3 → 4")
        await browser.should_not_see("Saved ·")
        await browser.should_not_see("Private question for the retry")
        await browser.should_not_see("Private error details")
        links = {
            link.props["href"]
            for link in browser.find(ui.link).elements
            if "Research Log" in str(link.text) and link.props.get("target") == "_blank"
        }
        assert links == {f"/job/{page.run_job.id}?tab=log", f"/job/{retry.id}?tab=log"}
        browser.find("Close details").click()
        assert limit.value == 4
        browser.find("Save plan").click()
        await browser.should_see("Plan saved", retries=30)
        browser.find(kind=ui.button, content="Developer details").click()
        await browser.should_see("Saved · max_iterations · 3 → 4", retries=30)
        await browser.should_not_see("Draft ·")


async def test_shared_plan_has_no_developer_details(
    database: Forwarder, plan_page: PlanPage
) -> None:
    page = plan_page
    async with user_simulation(root=_detail_page(page.reader, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.reader.token)
        await browser.open("/")
        await browser.should_see("The lit-a run")
        await browser.should_not_see("Developer details")


async def test_developer_details_require_a_current_owner_session(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine
) -> None:
    page = plan_page
    async with user_simulation(root=_detail_page(page.owner, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.owner.token)
        await browser.open("/")
        browser.find("OSAI settings").click()
        await browser.should_see(kind=ui.button, content="Developer details")
        async with test_engine.begin() as conn:
            await conn.execute(delete(Session).where(Session.user_id == page.owner.user.id))
        browser.find(kind=ui.button, content="Developer details").click()
        await browser.should_see("Refresh the page to check access.", retries=30)
        await browser.should_not_see("Attempt 1")
