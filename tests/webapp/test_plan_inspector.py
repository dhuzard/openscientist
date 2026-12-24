"""Exercise the owner's graph and equivalent list on a signed-in plan page."""

# ruff: noqa: F811
import pytest
from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Job, Session
from openscientist.database.models.analysis_log import AnalysisLog, AnalysisLogOutput
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage
from tests.webapp.test_osai_pages import (
    PlanPage,
    _click,
    _detail_page,
    _elements,
    _open,
    _poll_runs,
    plan_page,  # noqa: F401
)


async def test_selected_step_and_keyboard_list_survive_a_status_change(
    database: Forwarder, plan_page: PlanPage, served_page: ServedPage, test_engine: AsyncEngine
) -> None:
    page = plan_page
    client = await _open(served_page, page.owner, page.plan_job.id)
    steps = {
        button.props["data-step"]: button
        for button in _elements(client, ui.button)
        if "data-step" in button.props
    }
    assert list(steps) == ["lit-a", "lit-b", "synthesis"]
    _click(client, steps["synthesis"])
    [inspector] = [
        e for e in _elements(client, ui.column) if e.props.get("data-testid") == "run-inspector"
    ]
    assert steps["synthesis"].props["aria-pressed"] == "true"
    assert any(
        "Waits for The lit-b run" in str(e.text)
        for e in inspector.descendants()
        if isinstance(e, ui.label)
    )
    async with test_engine.begin() as conn:
        await conn.execute(update(Job).where(Job.id == page.run_job.id).values(status="failed"))
    await _poll_runs(client)
    assert steps["synthesis"] in _elements(client, ui.button)
    assert steps["synthesis"].props["aria-pressed"] == "true"
    assert any("Blocked" in str(e.text) for e in inspector.descendants() if isinstance(e, ui.label))


async def test_inspect_persisted_output_without_leaving_the_draft(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine
) -> None:
    page = plan_page
    async with AsyncSession(test_engine) as db:
        log = AnalysisLog(
            job_id=page.run_job.id,
            iteration=2,
            step_number=11,
            description="Count eligible records",
            action_type="execute_code",
        )
        db.add(log)
        await db.flush()
        db.add(
            AnalysisLogOutput(
                analysis_log_id=log.id, job_id=page.run_job.id, output="9 rows matched."
            )
        )
        await db.commit()
    async with user_simulation(root=_detail_page(page.owner, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.owner.token)
        await browser.open("/")
        browser.find("OSAI settings").click()
        with browser:
            limit = min(browser.find(ui.number).elements, key=lambda field: field.id)
            limit.set_value(4)
        browser.find("Inspect activity").click()
        await browser.should_see("9 rows matched.", retries=30)
        await browser.should_see("Count eligible records")
        assert limit.value == 4
        with browser:
            limit.set_value(5)
        await browser.should_see("9 rows matched.")
        with browser:
            search = next(
                field for field in browser.find(ui.input).elements if field.label == "Find a run"
            )
            search.set_value("synthesis")
        browser.find(kind=ui.button, content="The synthesis run").click()
        await browser.should_not_see("9 rows matched.")
        assert limit.value == 5


@pytest.mark.parametrize("revoke", ["child", "session"])
async def test_inspecting_rechecks_child_and_session(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine, revoke: str
) -> None:
    page = plan_page
    async with user_simulation(root=_detail_page(page.owner, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.owner.token)
        await browser.open("/")
        await browser.should_see("Inspect activity")
        # Exercise the open control before the next status poll can remove it.
        with browser:
            [inspect] = browser.find(kind=ui.button, content="Inspect activity").elements
            for timer in _elements(inspect.client, ui.timer):
                timer.deactivate()
        browser.find("Inspect activity").click()
        await browser.should_see("No activity recorded yet.", retries=30)
        async with test_engine.begin() as conn:
            if revoke == "child":
                await conn.execute(
                    update(Job)
                    .where(Job.id == page.run_job.id)
                    .values(owner_id=page.stranger.user.id, is_public=True)
                )
                warning = "Activity is no longer available."
            else:
                await conn.execute(delete(Session).where(Session.user_id == page.owner.user.id))
                warning = "Refresh the page to check access."
        browser.find("Inspect activity").click()
        await browser.should_see(warning, retries=30)
        await browser.should_not_see("No activity recorded yet.")


async def test_plan_reader_has_no_inspection_controls(
    database: Forwarder, plan_page: PlanPage, served_page: ServedPage
) -> None:
    client = await _open(served_page, plan_page.reader, plan_page.plan_job.id)
    assert not any("data-step" in b.props for b in _elements(client, ui.button))
    assert not any(
        str(plan_page.run_job.id) in str(link.props["href"]) for link in _elements(client, ui.link)
    )
    assert not any(
        e.props.get("data-testid") == "run-inspector" for e in _elements(client, ui.column)
    )


async def test_public_only_input_blocks_the_card_and_the_map_together(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine, served_page: ServedPage
) -> None:
    page = plan_page
    async with AsyncSession(test_engine) as db:
        db.add(
            Job(
                owner_id=page.owner.user.id,
                parent_job_id=page.plan_job.id,
                research_question="Second literature search",
                status="completed",
                brief={**(page.run_job.brief or {}), "run_key": "lit-b"},
            )
        )
        await db.execute(
            update(Job)
            .where(Job.id == page.run_job.id)
            .values(owner_id=page.stranger.user.id, is_public=True)
        )
        await db.commit()
    client = await _open(served_page, page.owner, page.plan_job.id)
    [card] = [c for c in _elements(client, ui.card) if c.props.get("data-run-key") == "synthesis"]
    [launch] = [b for b in card.descendants() if isinstance(b, ui.button) and b.text == "Launch"]
    assert not launch.enabled
    [summary] = [
        e for e in _elements(client, ui.label) if e.props.get("data-testid") == "plan-summary"
    ]
    assert "1 blocked" in summary.text
