"""Developer details in the owner's OSAI settings."""

# The imported plan_page fixture is injected by pytest.
# ruff: noqa: F811

from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Job, JobDataFile, Session
from openscientist.osai.plan import RunInput
from tests.admin_row import set_admin_settings_row
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage
from tests.webapp.test_osai_pages import (
    PlanPage,
    _buttons,
    _click,
    _detail_page,
    _elements,
    _open,
    _poll_runs,
    _shown,
    _texts,
    plan_page,  # noqa: F401
)


async def test_attempt_keeps_its_brief_and_limit_while_editing_and_polling(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine, served_page: ServedPage
) -> None:
    page = plan_page
    assert page.run_job.brief
    source = RunInput(
        run_key="lit-b",
        title="Previous report",
        research_question="What did the scout find?",
        job_id="not-for-display",
        file="inputs/lit-b-report.md",
    )
    brief = dict(
        page.run_job.brief,
        agent_name="Original scout",
        tools=["execute_code"],
        inputs=[source.model_dump(mode="json")],
    )
    async with AsyncSession(test_engine) as db:
        await db.execute(
            update(Job)
            .where(Job.id == page.run_job.id)
            .values(
                brief=brief, status="running", investigation_mode="coinvestigate", max_iterations=7
            )
        )
        db.add(
            JobDataFile(
                job_id=page.run_job.id,
                filename="private.txt",
                file_path="data/private.txt",
                file_type="other",
                file_size=20,
            )
        )
        await db.commit()
    client = await _open(served_page, page.owner, page.plan_job.id)
    attempt = "Original scout · Coinvestigate · 7 iterations"
    assert any(
        label.text == "This attempt" and _shown(label) for label in _elements(client, ui.label)
    )
    assert any(attempt in text for text in _texts(client))
    assert any(
        "1 uploaded file" in text and "execute_code" in text and "lit-b" in text
        for text in _texts(client)
    )
    assert all(
        "not-for-display" not in text and "private.txt" not in text for text in _texts(client)
    )
    _click(client, _buttons(client, "OSAI settings")[0])
    field = _elements(client, ui.number)[0]
    with client:
        field.set_value(6)
    await set_admin_settings_row(test_engine, max_iterations=4, max_concurrent_jobs=0)
    await _poll_runs(client)
    assert field in _elements(client, ui.number) and field.value == 6
    assert "Unsaved edits" in _texts(client)
    assert "Next run · Unsaved edits" in _texts(client)
    assert any(
        "Saved settings · Literature scout · Autonomous · 3 iterations" in text
        for text in _texts(client)
    )
    assert any("Literature scout · Autonomous · 6 iterations" in text for text in _texts(client))
    assert any("Current limit · 4 iterations" in text for text in _texts(client))
    assert any(attempt in text for text in _texts(client))
    with client:
        field.set_value(3)
    assert "Unsaved edits" not in _texts(client)
    async with test_engine.begin() as conn:
        await conn.execute(
            update(Job).where(Job.id == page.run_job.id).values(owner_id=page.reader.user.id)
        )
    await _poll_runs(client)
    assert not any(
        label.text == "This attempt" and _shown(label) for label in _elements(client, ui.label)
    )
    assert all("Original scout" not in text for text in _texts(client))


async def test_missing_attempt_fields_are_unknown_and_launch_saves_the_whole_draft(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine
) -> None:
    page = plan_page
    assert page.run_job.brief
    brief = {
        key: value for key, value in page.run_job.brief.items() if key not in {"tools", "inputs"}
    }
    async with test_engine.begin() as conn:
        await conn.execute(update(Job).where(Job.id == page.run_job.id).values(brief=brief))
    async with user_simulation(root=_detail_page(page.owner, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.owner.token)
        await browser.open("/")
        await browser.should_see("Uploaded data unknown")
        await browser.should_see("Optional tools unknown")
        await browser.should_see("Inputs unknown")
        browser.find("OSAI settings").click()
        with browser:
            title = browser.find(kind=ui.input, content="Plan title").elements.pop()
            title.set_value("My new plan title")
        await browser.should_see("Unsaved edits")
        browser.find("OSAI settings").click()
        await browser.should_see("Launching saves the entire plan first.")
        browser.find(kind=ui.button, content="Launch all ready runs").click()
        await browser.should_see("Launched 1 run", retries=30)
        await browser.should_not_see("Unsaved edits")
        await browser.should_see("Saved plan")
        await browser.should_not_see(kind=ui.label, content="OSAI's proposal")
        await browser.open("/")
        await browser.should_see("My new plan title")
        await browser.should_see("Saved plan")
        await browser.should_not_see("Unsaved edits")


async def test_renaming_a_run_keeps_its_saved_title_visible_until_save(
    database: Forwarder, plan_page: PlanPage
) -> None:
    page = plan_page
    async with user_simulation(root=_detail_page(page.owner, page.plan_job.id)) as browser:
        browser.http_client.cookies.set("session_token", page.owner.token)
        await browser.open("/")
        browser.find("OSAI settings").click()
        with browser:
            [card] = [
                c for c in browser.find(ui.card).elements if c.props.get("data-run-key") == "lit-a"
            ]
            [title] = [
                e for e in card.descendants() if isinstance(e, ui.input) and e.label == "Title"
            ]
            title.set_value("Recheck the follow-up cohort")
        previous = "Saved title · The lit-a run"
        await browser.should_see(previous)
        browser.find("OSAI settings").click()
        await browser.should_see(previous)
        browser.find("OSAI settings").click()
        with browser:
            title.set_value("")
        await browser.should_see(previous)
        with browser:
            title.set_value("The lit-a run")
        await browser.should_not_see(previous)
        with browser:
            title.set_value("Recheck the follow-up cohort")
            [limit] = [e for e in card.descendants() if isinstance(e, ui.number)]
            limit.set_value(4)
        await browser.should_see(previous)
        await browser.should_see("Saved settings · Literature scout")
        browser.find("Save plan").click()
        await browser.should_see("Plan saved", retries=30)
        await browser.should_not_see(previous)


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
