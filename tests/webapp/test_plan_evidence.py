"""The plan graph and its text equivalent in the signed-in plan page."""

# ruff: noqa: F811
import pytest
from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Job
from tests.db_outage import Forwarder
from tests.webapp.test_osai_pages import PlanPage, _detail_page, _poll_runs, plan_page  # noqa: F401


@pytest.mark.parametrize("earlier_success", [False, True])
async def test_graph_explains_when_a_failed_run_can_supply_a_report(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine, earlier_success: bool
) -> None:
    page = plan_page
    async with AsyncSession(test_engine) as db:
        jobs = [("lit-b", "completed")]
        if earlier_success:
            jobs.append(("lit-a", "failed"))
        else:
            await db.execute(update(Job).where(Job.id == page.run_job.id).values(status="failed"))
        for key, status in jobs:
            db.add(
                Job(
                    owner_id=page.owner.user.id,
                    parent_job_id=page.plan_job.id,
                    research_question="What did the scout find?",
                    brief={**(page.run_job.brief or {}), "run_key": key},
                    status=status,
                )
            )
        await db.commit()
    async with user_simulation(root=_detail_page(page.owner, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.owner.token)
        await browser.open("/")
        [graph] = browser.find(ui.mermaid).elements
        state = "Ready" if earlier_success else "Blocked"
        assert f"The synthesis run<br/>Synthesizer<br/>{state}" in graph.content
        await browser.should_see(f"Latest attempt {2 if earlier_success else 1} · failed")
        with browser:
            [mode] = browser.find(ui.toggle).elements
            mode.set_value("List")
        browser.find(kind=ui.button, content="The synthesis run").click()
        source = "Eligible report · The lit-a run · attempt 1"
        if earlier_success:
            await browser.should_see("Ready to launch")
            [link] = browser.find(kind=ui.link, content=source).elements
            assert link.props["href"] == f"/job/{page.run_job.id}?tab=log"
            assert link.props["target"] == "_blank"
            assert "Research Log" in link.props["aria-label"]
        else:
            await browser.should_see("Blocked: The lit-a run failed. Run it again.")
            await browser.should_not_see(source)


async def test_poll_removes_the_source_link_when_only_public_access_remains(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine
) -> None:
    page = plan_page
    async with user_simulation(root=_detail_page(page.owner, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.owner.token)
        await browser.open("/")
        with browser:
            [mode] = browser.find(ui.toggle).elements
            mode.set_value("List")
        browser.find(kind=ui.button, content="The synthesis run").click()
        [source] = browser.find(kind=ui.link, content="Eligible report").elements
        assert source.props["href"] == f"/job/{page.run_job.id}?tab=log"
        async with test_engine.begin() as conn:
            await conn.execute(
                update(Job).where(Job.id == page.run_job.id).values(owner_id=page.stranger.user.id)
            )
        await _poll_runs(source.client)
        assert source.is_deleted
        await browser.should_not_see("Eligible report")


async def test_sharing_only_the_plan_exposes_no_attempts_or_readiness(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine
) -> None:
    page = plan_page
    async with test_engine.begin() as conn:
        await conn.execute(update(Job).where(Job.id == page.run_job.id).values(is_public=False))
    async with user_simulation(root=_detail_page(page.reader, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.reader.token)
        await browser.open("/")
        await browser.should_see("The synthesis run")
        [graph] = browser.find(ui.mermaid).elements
        assert "Ready" not in graph.content and "Finished" not in graph.content
        await browser.should_not_see("Latest attempt")
        await browser.should_not_see("Eligible report")
        await browser.should_not_see("Ready to launch")
        assert not any(
            str(page.run_job.id) in str(element.props) for element in graph.client.elements.values()
        )
