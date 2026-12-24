"""The OSAI pages: starting OSAI from /new, a plan job's Research plan tab as
its owner, a share and a public reader see it, and the role card of a run."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import app, background_tasks, storage, ui
from nicegui.client import Client
from nicegui.testing import user_simulation
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import (
    Job,
    JobShare,
    ResearchPlan,
    Session,
    User,
)
from openscientist.job_manager import JobManager
from openscientist.osai.plan import (
    ANALYSIS_PLAN_LABELS,
    PlanSpec,
    RunBrief,
)
from openscientist.webapp_components.pages import new_job
from openscientist.webapp_components.pages.job_detail import job_detail_page, plan_editor
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row
from tests.db_outage import Forwarder
from tests.osai.plans import catalog, plan, run
from tests.webapp.conftest import OpenPage, ServedPage

_GOAL = "How do gut microbes change anxiety-like behaviour in adult mice?"


async def _until(condition: Callable[[], bool], what: str) -> None:
    """Wait for what a click redraws on a later turn of the loop."""
    deadline = asyncio.get_running_loop().time() + 10
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, f"{what} within 10 s"
        await asyncio.sleep(0.02)


def _click(client: Client, button: ui.button) -> None:
    """Fire the button's click the way NiceGUI's socket handler does."""
    listener = next(iter(button._event_listeners.values()))
    assert listener.handler is not None
    with client, button.parent_slot or nullcontext():
        listener.handler(None)


async def _click_and_wait(
    client: Client, button: ui.button, monkeypatch: pytest.MonkeyPatch, *, clicks: int = 1
) -> None:
    """Fire the click, ``clicks`` times in a row, and run every handler to its
    end. The handlers run together, as a double click's do."""
    listener = next(iter(button._event_listeners.values()))
    assert listener.handler is not None
    scheduled: list[tuple[Awaitable[None], AbstractContextManager[object]]] = []

    def capture(
        awaitable: Awaitable[None],
        *,
        context: AbstractContextManager[object] | None = None,
        **_: object,
    ) -> None:
        scheduled.append((awaitable, context or nullcontext()))

    async def handle(awaitable: Awaitable[None], slot: AbstractContextManager[object]) -> None:
        with client, slot:
            await awaitable

    storage.request_contextvar.set(listener.request)
    with monkeypatch.context() as patch:
        patch.setattr(background_tasks, "create_or_defer", capture)
        with client, button.parent_slot or nullcontext():
            for _ in range(clicks):
                listener.handler(None)
    assert len(scheduled) == clicks
    await asyncio.gather(*(handle(awaitable, slot) for awaitable, slot in scheduled))


def _elements[E: ui.element](client: Client, kind: type[E]) -> list[E]:
    return [e for e in client.elements.values() if isinstance(e, kind)]


def _buttons(client: Client, text: str) -> list[ui.button]:
    return [b for b in _elements(client, ui.button) if b.text == text]


def _texts(client: Client) -> list[str]:
    return [str(e.text) for e in _elements(client, ui.label)] + [
        str(e.text) for e in _elements(client, ui.link)
    ]


def _shown(element: ui.element) -> bool:
    """Whether the element and every element around it are visible."""
    current: ui.element | None = element
    while current is not None:
        if not current.visible:
            return False
        current = current.parent_slot.parent if current.parent_slot else None
    return True


async def _plan_row(engine: AsyncEngine, job_id: UUID) -> ResearchPlan:
    async with AsyncSession(engine) as db:
        return (
            await db.execute(select(ResearchPlan).where(ResearchPlan.job_id == job_id))
        ).scalar_one()


def _opened(client: Client) -> list[object]:
    return [data for _target, kind, data in client.outbox.messages if kind == "open"]


@dataclass
class Viewer:
    user: User
    token: str


@dataclass
class PlanPage:
    owner: Viewer
    reader: Viewer
    stranger: Viewer
    plan_job: Job
    run_job: Job
    jobs_root: Path
    manager: JobManager


async def _viewer(db: AsyncSession, name: str) -> Viewer:
    user = User(email=f"{name}-{uuid4().hex}@osai.test", name=name, is_approved=True)
    db.add(user)
    await db.flush()
    login, token = Session.issue(user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1))
    db.add(login)
    return Viewer(user, token)


@pytest_asyncio.fixture
async def plan_page(
    test_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[PlanPage]:
    """A finished, public plan job with OSAI's proposal, shared with a reader,
    and one run launched from it, all committed. New jobs stay queued."""
    jobs_root = tmp_path / "jobs"
    proposal = plan(
        run("lit-a"),
        run("lit-b"),
        run("synthesis", agent="synthesizer", depends_on=["lit-a", "lit-b"]),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await _viewer(db, "Owner")
        reader = await _viewer(db, "Reader")
        stranger = await _viewer(db, "Stranger")
        plan_job = Job(
            owner_id=owner.user.id,
            research_question=_GOAL,
            kind="plan",
            status="completed",
            is_public=True,
            short_title=proposal.title,
        )
        db.add(plan_job)
        await db.flush()
        brief = RunBrief(
            plan_title=proposal.title,
            plan_question=proposal.research_question,
            run_key="lit-a",
            run_title="The lit-a run",
            agent="literature-scout",
            objective="An evidence table with PMIDs",
            skills=["literature--systematic-search"],
        )
        run_job = Job(
            owner_id=owner.user.id,
            research_question="What does the lit-a run find?",
            parent_job_id=plan_job.id,
            brief=brief.model_dump(mode="json"),
            status="completed",
            is_public=True,
        )
        db.add_all(
            [
                run_job,
                ResearchPlan(
                    job_id=plan_job.id,
                    catalog=catalog().model_dump(mode="json"),
                    proposed=proposal.model_dump(mode="json"),
                ),
                JobShare(
                    job_id=plan_job.id,
                    shared_with_user_id=reader.user.id,
                    permission_level="view",
                ),
            ]
        )
        await db.flush()
        for job in (plan_job, run_job):
            (jobs_root / str(job.id)).mkdir(parents=True)
        await db.commit()
    await set_admin_settings_row(test_engine, max_concurrent_jobs=0)
    manager = JobManager(jobs_dir=jobs_root)
    monkeypatch.setattr(web_app._state, "job_manager", manager)
    yield PlanPage(owner, reader, stranger, plan_job, run_job, jobs_root, manager)
    await reset_admin_settings_row(test_engine)
    async with AsyncSession(test_engine) as db:
        users = [owner.user.id, reader.user.id, stranger.user.id]
        await db.execute(delete(Job).where(Job.owner_id.in_(users)))
        await db.execute(delete(User).where(User.id.in_(users)))
        await db.commit()


def _detail_page(viewer: Viewer, job_id: UUID) -> Callable[[], Awaitable[None]]:
    async def build() -> None:
        app.storage.user.update(
            {
                "user_id": str(viewer.user.id),
                "email": viewer.user.email,
                "name": viewer.user.name,
                "is_admin": False,
                "is_approved": True,
                "can_start_jobs": True,
                "authenticated": True,
            }
        )
        await job_detail_page.__wrapped__(str(job_id))  # type: ignore[attr-defined]

    return build


async def _open(served_page: ServedPage, viewer: Viewer, job_id: UUID) -> Client:
    client, _ = await served_page(viewer.token, _detail_page(viewer, job_id), lambda c: None)
    return client


async def _launched(engine: AsyncEngine, page: PlanPage) -> list[Job]:
    """The jobs launched from the page's plan, besides the fixture's run."""
    async with AsyncSession(engine) as db:
        rows = await db.execute(
            select(Job).where(Job.parent_job_id == page.plan_job.id, Job.id != page.run_job.id)
        )
        return list(rows.scalars())


def _remove_button(client: Client, run_key: str) -> ui.button:
    [card] = [c for c in _elements(client, ui.card) if c.props.get("data-run-key") == run_key]
    [button] = [
        b
        for b in card.descendants()
        if isinstance(b, ui.button) and b.props.get("icon") == "delete"
    ]
    return button


def _graph_keys(client: Client) -> list[str]:
    """The run titles the plan graph draws, in the order of the plan."""
    [graph] = [
        m for m in _elements(client, ui.mermaid) if m.props.get("data-testid") == "plan-graph"
    ]
    titles = re.findall(r'\["The ([\w-]+) run<br/>', str(graph.content))
    return titles


def _tab_labels(client: Client) -> list[str]:
    return [tab.props["label"] for tab in _elements(client, ui.tab)]


@pytest.mark.asyncio
async def test_the_owner_edits_and_launches_the_plan(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)

    # A plan job writes no report and has no chat.
    assert _tab_labels(client) == ["Research plan", "Research Log"]
    assert "OSAI's proposal" in _texts(client)
    assert _buttons(client, "Save plan") and _buttons(client, "Launch all ready runs")
    # lit-a already has a finished job, lit-b is ready, the synthesis waits for lit-b.
    assert [b.enabled for b in _buttons(client, "Run again")] == [True]
    assert [b.enabled for b in _buttons(client, "Launch")] == [True, False]
    assert "Waits for The lit-b run" in _texts(client)
    assert "1 finished, 1 ready, 1 waiting" in _texts(client)
    assert _graph_keys(client) == ["lit-a", "lit-b", "synthesis"]

    await _click_and_wait(client, _buttons(client, "Launch")[0], monkeypatch)

    [job] = await _launched(test_engine, plan_page)
    assert job.owner_id == plan_page.owner.user.id
    assert job.brief is not None and job.brief["run_key"] == "lit-b"
    assert (await _plan_row(test_engine, plan_page.plan_job.id)).edited is not None, (
        "launching saves the plan first"
    )
    # A launched run stays in the plan.
    assert not _remove_button(client, "lit-b").enabled
    assert _remove_button(client, "synthesis").enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("button", ["Launch", "Launch all ready runs"])
async def test_launch_refuses_an_edit_saved_after_the_click(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    button: str,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    save = plan_editor.save_plan
    changed_question = "What does the other tab ask instead?"

    async def save_then_edit(
        manager: JobManager, job_id: UUID, owner: UUID, reviewed: PlanSpec, *, version: datetime
    ) -> datetime:
        saved = await save(manager, job_id, owner, reviewed, version=version)
        other_edit = reviewed.model_copy(deep=True)
        other_edit.runs[1].research_question = changed_question
        await save(manager, job_id, owner, other_edit, version=saved)
        return saved

    monkeypatch.setattr(plan_editor, "save_plan", save_then_edit)
    await _click_and_wait(client, _buttons(client, button)[0], monkeypatch)

    row = await _plan_row(test_engine, plan_page.plan_job.id)
    assert PlanSpec.model_validate(row.edited).runs[1].research_question == changed_question
    assert await _launched(test_engine, plan_page) == []
    assert "The plan changed before launch. Reload the page and review the plan." in _notices(
        client
    )


@pytest.mark.asyncio
async def test_a_share_reads_the_plan_without_the_form(
    database: Forwarder, plan_page: PlanPage, served_page: ServedPage
) -> None:
    client = await _open(served_page, plan_page.reader, plan_page.plan_job.id)

    assert _tab_labels(client) == ["Research plan", "Research Log"]
    texts = _texts(client)
    assert "Gut microbes and anxiety" in texts
    assert {"The lit-a run", "The lit-b run", "The synthesis run"} <= set(texts)
    assert not _buttons(client, "Save plan")
    assert not _buttons(client, "OSAI settings")
    assert not _buttons(client, "Launch")
    assert not _buttons(client, "Launch all ready runs")
    assert _graph_keys(client) == ["lit-a", "lit-b", "synthesis"]


@pytest.mark.asyncio
async def test_a_public_reader_sees_no_plan(
    database: Forwarder, plan_page: PlanPage, served_page: ServedPage
) -> None:
    client = await _open(served_page, plan_page.stranger, plan_page.plan_job.id)

    texts = _texts(client)
    assert "The plan is not shown here" in texts
    assert "The lit-a run" not in texts
    assert not _buttons(client, "Save plan")
    assert not _buttons(client, "OSAI settings")
    assert not _buttons(client, "Download plan (JSON)")


@pytest.mark.asyncio
async def test_a_run_names_its_role_and_links_its_plan_for_the_owner_only(
    database: Forwarder, plan_page: PlanPage, served_page: ServedPage
) -> None:
    owners = await _open(served_page, plan_page.owner, plan_page.run_job.id)
    links = [
        link for link in _elements(owners, ui.link) if str(link.text).startswith("Research plan: ")
    ]
    assert [link.props["href"] for link in links] == [f"/job/{plan_page.plan_job.id}"]
    assert 'Role: Literature scout for the run "The lit-a run"' in _texts(owners)
    assert "Skills: systematic-search" in _texts(owners)

    # A public reader of the run learns nothing of the plan it belongs to.
    strangers = await _open(served_page, plan_page.stranger, plan_page.run_job.id)
    assert not any(text.startswith("Research plan") for text in _texts(strangers))
    assert not any(text.startswith("Role: ") for text in _texts(strangers))


@pytest_asyncio.fixture
async def osai_user(test_engine: AsyncEngine) -> AsyncIterator[Viewer]:
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        viewer = await _viewer(db, "Planner")
        await db.commit()
    await set_admin_settings_row(test_engine, osai_enabled=True)
    yield viewer
    await reset_admin_settings_row(test_engine)
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id == viewer.user.id))
        await db.execute(delete(User).where(User.id == viewer.user.id))
        await db.commit()


@pytest.mark.asyncio
async def test_work_with_osai_starts_a_plan_job(
    database: Forwarder,
    osai_user: Viewer,
    signed_in_page: OpenPage,
    test_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(manager, "_run_job", lambda job_id, run_mode="discovery": None)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: manager)
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))

    client = await signed_in_page(osai_user.token, new_job.new_job_page)
    [mode] = _elements(client, ui.toggle)
    [iterations] = _elements(client, ui.number)
    [button] = [b for b in _elements(client, ui.button) if b.text == "Start Discovery"]
    assert not _shown(iterations)
    _click(client, _buttons(client, "Discovery settings")[0])
    assert _shown(iterations)

    with client:
        mode.value = "osai"
    assert button.text == "Start OSAI"
    assert not _shown(iterations), "OSAI sets the runs' iterations, not the page"
    [goal] = _elements(client, ui.textarea)
    goal.value = "I want to understand how gut microbes affect anxiety in mice."

    await _click_and_wait(client, button, monkeypatch)

    async with AsyncSession(test_engine) as db:
        [job] = (
            (await db.execute(select(Job).where(Job.owner_id == osai_user.user.id))).scalars().all()
        )
    stored = await _plan_row(test_engine, job.id)
    assert job.kind == "plan"
    assert job.research_question == goal.value
    assert job.max_iterations == 1
    assert stored.proposed is None
    assert {agent["key"] for agent in stored.catalog["agents"]} >= {"literature-scout"}
    assert _opened(client) == [{"path": f"/job/{job.id}", "new_tab": False}]


@pytest.mark.asyncio
async def test_the_new_page_offers_osai_only_while_an_administrator_allows_it(
    database: Forwarder,
    osai_user: Viewer,
    signed_in_page: OpenPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    client = await signed_in_page(osai_user.token, new_job.new_job_page)
    [mode] = _elements(client, ui.toggle)
    assert "Work with OSAI" in str(mode.options)

    await set_admin_settings_row(test_engine, osai_enabled=False)
    try:
        off = await signed_in_page(osai_user.token, new_job.new_job_page)
    finally:
        await reset_admin_settings_row(test_engine)
    [off_mode] = _elements(off, ui.toggle)
    assert "Work with OSAI" not in str(off_mode.options)
    assert not _shown(off_mode)
    assert "Start Discovery" in [b.text for b in _elements(off, ui.button)]


@pytest.mark.asyncio
async def test_last_unlaunched_run_cannot_be_removed(
    database: Forwarder, plan_page: PlanPage, served_page: ServedPage, test_engine: AsyncEngine
) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(delete(Job).where(Job.id == plan_page.run_job.id))
        await conn.execute(
            update(ResearchPlan)
            .where(ResearchPlan.job_id == plan_page.plan_job.id)
            .values(proposed=plan(run("lit-a")).model_dump(mode="json"))
        )
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    assert not _remove_button(client, "lit-a").enabled


@pytest.mark.asyncio
async def test_only_attached_servers_are_available_in_the_editor(
    database: Forwarder, plan_page: PlanPage, served_page: ServedPage, test_engine: AsyncEngine
) -> None:
    proposal = plan(run("lit-a", mcp_servers=["allen-brain"]))
    async with test_engine.begin() as conn:
        await conn.execute(
            update(ResearchPlan)
            .where(ResearchPlan.job_id == plan_page.plan_job.id)
            .values(proposed=proposal.model_dump(mode="json"))
        )
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    [picker] = [s for s in _elements(client, ui.select) if s.label == "MCP servers"]
    assert picker.options == {"openscientist-tools": "OpenScientist tools"}
    assert picker.value == []
    assert "Unavailable MCP servers · allen-brain" in _texts(client)


@pytest.mark.asyncio
async def test_expert_choices_survive_collapse_save_and_reload(
    database: Forwarder, plan_page: PlanPage, test_engine: AsyncEngine
) -> None:
    root = _detail_page(plan_page.owner, plan_page.plan_job.id)
    async with user_simulation(root=root) as browser:
        browser.http_client.cookies.set("session_token", plan_page.owner.token)
        await browser.open("/")
        await browser.should_see("OSAI settings")
        await browser.should_not_see(kind=ui.select, content="Agent")
        browser.find("OSAI settings").click()
        await browser.should_see(kind=ui.select, content="Agent")
        with browser:
            [card] = [
                c for c in browser.find(ui.card).elements if c.props.get("data-run-key") == "lit-b"
            ]
            selects = {s.label: s for s in card.descendants() if isinstance(s, ui.select)}
            selects["Tools"].set_value(["search_pubmed"])
            selects["MCP servers"].set_value(["openscientist-tools"])
            selects["Builds on"].set_value(["lit-a"])
            [iterations] = [n for n in card.descendants() if isinstance(n, ui.number)]
            iterations.set_value(4.0)
        browser.find("OSAI settings").click()
        await browser.should_not_see(kind=ui.select, content="Agent")
        await browser.should_see("4 iterations")
        await browser.should_see("search_pubmed · MCP · OpenScientist tools · Builds on 1 run")
        await browser.should_see("7 iterations in all")
        browser.find("Save plan").click()
        await browser.should_see("Plan saved")
        edited = (await _plan_row(test_engine, plan_page.plan_job.id)).edited
        assert edited is not None
        run = edited["runs"][1]
        assert run["max_iterations"] == 4
        assert run["tools"] == ["search_pubmed"]
        assert run["mcp_servers"] == ["openscientist-tools"]
        assert run["depends_on"] == ["lit-a"]
        await browser.open("/")
        await browser.should_see("4 iterations")
        browser.find("OSAI settings").click()
        await browser.should_see(kind=ui.select, content="Agent")
        assert [n.value for n in sorted(browser.find(ui.number).elements, key=lambda n: n.id)] == [
            3,
            4,
            3,
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "mode", "summary"),
    [
        (1, "coinvestigate", "Coinvestigate · 1 iteration · No feedback pause"),
        (
            2,
            "coinvestigate",
            "Coinvestigate · 2 iterations · May pause between iterations for feedback",
        ),
        (1, "autonomous", "Autonomous · 1 iteration"),
    ],
)
async def test_role_card_shows_feedback_pause_expectation_after_save_and_reload(
    database: Forwarder,
    plan_page: PlanPage,
    test_engine: AsyncEngine,
    limit: int,
    mode: str,
    summary: str,
) -> None:
    async with user_simulation(
        root=_detail_page(plan_page.owner, plan_page.plan_job.id)
    ) as browser:
        browser.http_client.cookies.set("session_token", plan_page.owner.token)
        await browser.open("/")
        browser.find("OSAI settings").click()
        await browser.should_see(kind=ui.select, content="Agent")
        with browser:
            [card] = [
                c for c in browser.find(ui.card).elements if c.props.get("data-run-key") == "lit-b"
            ]
            [iterations] = [e for e in card.descendants() if isinstance(e, ui.number)]
            [mode_field] = [e for e in card.descendants() if isinstance(e, ui.toggle)]
            iterations.set_value(limit)
            mode_field.set_value(mode)
        browser.find("OSAI settings").click()
        await browser.should_see(f"Literature scout · {summary}")
        if mode == "autonomous":
            await browser.should_not_see("No feedback pause")
            await browser.should_not_see("May pause between iterations for feedback")
        browser.find("Save plan").click()
        await browser.should_see("Plan saved", retries=30)
        edited = (await _plan_row(test_engine, plan_page.plan_job.id)).edited
        assert edited is not None
        assert edited["runs"][1]["max_iterations"] == limit
        assert edited["runs"][1]["investigation_mode"] == mode
        assert not await _launched(test_engine, plan_page)
        await browser.open("/")
        await browser.should_see(f"Literature scout · {summary}")
        await browser.should_not_see(kind=ui.select, content="Agent")


@pytest.mark.asyncio
async def test_a_new_admin_limit_reveals_the_affected_run_and_stops_launch(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    [toggle] = _buttons(client, "OSAI settings")
    _click(client, toggle)
    field = _elements(client, ui.number)[1]
    with client:
        field.set_value(5)
    _click(client, toggle)
    await set_admin_settings_row(test_engine, max_iterations=4, max_concurrent_jobs=0)
    await _click_and_wait(client, _buttons(client, "Launch")[0], monkeypatch)
    assert _shown(field) and field.value == 5
    assert field.error is not None and "at most 4" in field.error
    assert (await _plan_row(test_engine, plan_page.plan_job.id)).edited is None
    assert await _launched(test_engine, plan_page) == []


@pytest.mark.asyncio
async def test_an_invalid_nested_field_is_revealed_on_save(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    [toggle] = _buttons(client, "OSAI settings")
    _click(client, toggle)
    expansions = [e for e in _elements(client, ui.expansion) if e.text == "Analysis plan"]
    field = [i for i in _elements(client, ui.input) if i.props.get("label") == "Planned test"][1]
    with client:
        field.value = "x" * 601
    _click(client, toggle)
    assert not _shown(field)
    await _click_and_wait(client, _buttons(client, "Save plan")[0], monkeypatch)
    assert _shown(field) and expansions[1].value
    assert any(
        kind == "run_javascript" and "scrollIntoView" in data["code"]
        for _, kind, data in client.outbox.messages
    )
    assert any(
        kind == "run_javascript"
        and f"runMethod({field.id}," in data["code"]
        and "focus" in data["code"]
        for _, kind, data in client.outbox.messages
    )
    assert (await _plan_row(test_engine, plan_page.plan_job.id)).edited is None


@pytest.mark.asyncio
async def test_every_save_stores_the_title_as_the_form_shows_it(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    [title] = [i for i in _elements(client, ui.input) if i.props.get("label") == "Plan title"]
    [save] = _buttons(client, "Save plan")

    for wanted in ("Microbes and anxiety, first take", "Microbes and anxiety, second take"):
        with client:
            title.value = wanted
        await _click_and_wait(client, save, monkeypatch)
        edited = (await _plan_row(test_engine, plan_page.plan_job.id)).edited
        assert edited is not None and edited["title"] == wanted


@pytest.mark.asyncio
async def test_a_proposal_naming_an_unknown_agent_opens_for_its_owner_to_fix(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: the plan job's container writes the proposal, and an agent
    the catalog does not offer must not break the owner's page."""
    async with AsyncSession(test_engine) as db:
        stored = (
            await db.execute(
                select(ResearchPlan).where(ResearchPlan.job_id == plan_page.plan_job.id)
            )
        ).scalar_one()
        stored.proposed = plan(run("lit-a"), run("lit-b", agent="stranger-agent")).model_dump(
            mode="json"
        )
        await db.commit()

    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    await _click_and_wait(client, _buttons(client, "Save plan")[0], monkeypatch)

    assert (await _plan_row(test_engine, plan_page.plan_job.id)).edited is None
    assert any('there is no agent "stranger-agent"' in text for text in _texts(client))


@pytest.mark.asyncio
async def test_a_run_waiting_for_feedback_links_the_owner_to_the_run(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
) -> None:
    async with AsyncSession(test_engine) as db:
        await db.execute(
            update(Job).where(Job.id == plan_page.run_job.id).values(status="awaiting_feedback")
        )
        await db.commit()

    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)

    assert "Waiting for your feedback" in _texts(client)
    [give] = _buttons(client, "Give feedback")
    assert give.props["href"] == f"/job/{plan_page.run_job.id}"
    # The card offers no launch of a run that is under way.
    [card] = [c for c in _elements(client, ui.card) if c.props.get("data-run-key") == "lit-a"]
    assert not [b for b in card.descendants() if isinstance(b, ui.button) and b.text == "Launch"]
    assert "Give feedback" not in {b.text for b in _elements(client, ui.button) if b is not give}


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["A revised title", ""], ids=["valid", "incomplete"])
async def test_live_feedback_survives_another_runs_draft(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    title: str,
) -> None:
    page = plan_page
    async with test_engine.begin() as conn:
        await conn.execute(
            update(Job)
            .where(Job.id == page.run_job.id)
            .values(status="running", investigation_mode="coinvestigate")
        )
    client = await _open(served_page, page.owner, page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    [a, b, _] = [c for c in _elements(client, ui.card) if c.props.get("data-run-key")]
    [field] = [e for e in b.descendants() if isinstance(e, ui.input) and e.label == "Title"]
    with client:
        field.set_value(title)
    async with test_engine.begin() as conn:
        await conn.execute(
            update(Job).where(Job.id == page.run_job.id).values(status="awaiting_feedback")
        )
    await asyncio.gather(_poll_runs(client), _poll_runs(client))

    [give] = _buttons(client, "Give feedback")
    assert give in a.descendants() and _shown(give)
    assert give.props["href"] == f"/job/{page.run_job.id}"
    assert give.props["target"] == "_blank" and give.props["rel"] == "noopener"
    assert "new tab" in give.props["aria-label"]
    assert field in b.descendants() and _shown(field) and field.value == title
    assert bool(field.error) == (not title)
    assert _buttons(client, "Launch all ready runs")[0].enabled == bool(title)
    assert any(button.enabled for button in _buttons(client, "Launch")) == bool(title)
    if not title:
        assert field.error == "Use at least 3 characters."
        with client:
            field.set_value("A corrected title")
        assert not field.error
        assert any(button.enabled for button in _buttons(client, "Launch"))
    assert (await _plan_row(test_engine, page.plan_job.id)).edited is None
    assert not await _launched(test_engine, page)


async def _poll_runs(client: Client) -> None:
    [tick] = [
        timer.callback
        for timer in _elements(client, ui.timer)
        if timer.callback is not None and timer.callback.__name__ == "_poll"
    ]
    with client:
        await tick()


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", ["deleted", "private", "public"])
async def test_feedback_disappears_when_an_attempt_is_no_longer_owned(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    removed: str,
) -> None:
    page = plan_page
    child = Job.id == page.run_job.id
    async with test_engine.begin() as conn:
        await conn.execute(update(Job).where(child).values(status="awaiting_feedback"))
    client = await _open(served_page, page.owner, page.plan_job.id)
    assert _buttons(client, "Give feedback")
    _click(client, _buttons(client, "OSAI settings")[0])
    field = [e for e in _elements(client, ui.input) if e.label == "Title"][1]
    with client:
        field.set_value("")
    async with test_engine.begin() as conn:
        if removed == "deleted":
            await conn.execute(delete(Job).where(child))
        else:
            await conn.execute(
                update(Job)
                .where(child)
                .values(owner_id=page.stranger.user.id, is_public=removed == "public")
            )
    await _poll_runs(client)
    assert not _buttons(client, "Give feedback")
    assert "Waiting for your feedback" not in _texts(client)
    assert ("Job 1" in _texts(client)) == (removed == "public")
    assert _remove_button(client, "lit-a").enabled == (removed != "public")
    assert field in _elements(client, ui.input) and field.value == ""
    assert not any(button.enabled for button in _buttons(client, "Launch"))


@pytest.mark.asyncio
async def test_live_feedback_does_not_accept_a_stale_plan(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = plan_page
    client = await _open(served_page, page.owner, page.plan_job.id)
    row = await _plan_row(test_engine, page.plan_job.id)
    changed = PlanSpec.model_validate(row.proposed)
    changed.title = "Another tab saved this plan"
    await plan_editor.save_plan(
        page.manager, page.plan_job.id, page.owner.user.id, changed, version=row.updated_at
    )
    async with test_engine.begin() as conn:
        await conn.execute(
            update(Job).where(Job.id == page.run_job.id).values(status="awaiting_feedback")
        )
    await _poll_runs(client)
    [give] = _buttons(client, "Give feedback")
    assert give.props["href"] == f"/job/{page.run_job.id}"
    await _click_and_wait(client, _buttons(client, "Launch")[0], monkeypatch)
    assert "The plan changed since this page loaded it. Reload the page." in _notices(client)
    saved = await _plan_row(test_engine, page.plan_job.id)
    assert PlanSpec.model_validate(saved.edited).title == changed.title
    assert not await _launched(test_engine, page)


@pytest.mark.asyncio
async def test_combine_preselects_the_finished_runs_and_adds_a_run(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
) -> None:
    (plan_page.jobs_root / str(plan_page.run_job.id) / "final_report.md").write_text("# Lit A\n")
    await _finished_run(test_engine, plan_page, "lit-b", "# Lit B\n")
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    _click(client, _buttons(client, "Combine finished runs")[0])
    [chosen] = [
        s for s in _elements(client, ui.select) if s.props.get("label") == "Runs to combine"
    ]
    assert chosen.value == ["lit-a", "lit-b"]

    _click(client, _buttons(client, "Add the run")[0])
    await _until(lambda: "Run synthesis-of-the-finished-runs" in _texts(client), "the new run")
    edited = (await _plan_row(test_engine, plan_page.plan_job.id)).edited
    assert edited is None, "adding a run leaves saving to the owner"


@pytest.mark.asyncio
async def test_combine_offers_every_agent_that_reads_the_reports_of_earlier_runs(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
) -> None:
    (plan_page.jobs_root / str(plan_page.run_job.id) / "final_report.md").write_text("# Lit A\n")
    await _finished_run(test_engine, plan_page, "lit-b", "# Lit B\n")
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    _click(client, _buttons(client, "Combine finished runs")[0])

    # The dialog's select comes after those of the runs in the form.
    agent = [s for s in _elements(client, ui.select) if s.props.get("label") == "Agent"][-1]
    readers = {a.key: a.name for a in catalog().agents if a.needs_inputs}
    assert agent.options == readers
    assert {"critic", "synthesizer", "report-writer", "reproducibility-auditor"} <= set(readers)


@pytest.mark.asyncio
async def test_the_owner_registers_an_analysis_plan_that_readers_see(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    expansions = [e for e in _elements(client, ui.expansion) if e.text == "Analysis plan"]
    assert len(expansions) == 3
    assert not any(e.value for e in expansions), "the analysis plan starts collapsed"
    planned = [i for i in _elements(client, ui.input) if i.props.get("label") == "Planned test"]
    with client:
        planned[1].value = "Two-sided Welch t-test"
    await _click_and_wait(client, _buttons(client, "Save plan")[0], monkeypatch)
    edited = (await _plan_row(test_engine, plan_page.plan_job.id)).edited
    assert edited is not None
    assert edited["runs"][1]["analysis_plan"]["planned_test"] == "Two-sided Welch t-test"

    reader = await _open(served_page, plan_page.reader, plan_page.plan_job.id)
    assert "Planned test: Two-sided Welch t-test" in _texts(reader)


@pytest.mark.asyncio
async def test_the_analysis_plan_of_a_launched_run_cannot_be_typed_over(
    database: Forwarder, plan_page: PlanPage, served_page: ServedPage
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    labels = set(ANALYSIS_PLAN_LABELS.values())
    fields = [i for i in _elements(client, ui.input) if i.props.get("label") in labels]
    assert len(fields) == 3 * len(labels)
    # The fixture launched lit-a, the first run, and neither of the others.
    assert [field.enabled for field in fields] == [False] * len(labels) + [True] * 2 * len(labels)
    assert "This run was launched, so its analysis plan stays as it was registered." in _texts(
        client
    )


async def _finished_run(
    engine: AsyncEngine, page: PlanPage, run_key: str, report: str, **fields: object
) -> Job:
    """A finished job of the page's plan for ``run_key``, with its report."""
    brief = RunBrief(
        plan_title="Gut microbes and anxiety",
        plan_question=_GOAL,
        run_key=run_key,
        run_title=f"The {run_key} run",
        agent="literature-scout",
    )
    async with AsyncSession(engine, expire_on_commit=False) as db:
        job = Job(
            owner_id=page.owner.user.id,
            research_question=f"What does the {run_key} run find?",
            parent_job_id=page.plan_job.id,
            brief=brief.model_dump(mode="json"),
            status="completed",
            **fields,
        )
        db.add(job)
        await db.commit()
    (page.jobs_root / str(job.id)).mkdir(parents=True)
    (page.jobs_root / str(job.id) / "final_report.md").write_text(report)
    return job


def _notices(client: Client) -> list[str]:
    return [data["message"] for _target, kind, data in client.outbox.messages if kind == "notify"]


@pytest.mark.asyncio
async def test_a_plan_too_large_to_store_is_refused_on_the_page_with_the_problem(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: the save raised the column's size constraint as an error."""
    # Four bytes a character: the proposal stays under the size a plan may
    # take, and one more long text takes the owner's version over it.
    wide = "\U0001f9a0"
    proposal = plan(
        *(
            run(
                f"lit-{letter}",
                objective=wide * 6000,
                research_question=wide * (4000 if letter in "abc" else 10),
            )
            for letter in "abcdefgh"
        )
    )
    async with AsyncSession(test_engine) as db:
        stored = (
            await db.execute(
                select(ResearchPlan).where(ResearchPlan.job_id == plan_page.plan_job.id)
            )
        ).scalar_one()
        stored.proposed = proposal.model_dump(mode="json")
        await db.commit()
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    [background] = [
        t for t in _elements(client, ui.textarea) if t.props.get("label") == "Background"
    ]
    with client:
        background.value = wide * 6000

    await _click_and_wait(client, _buttons(client, "Save plan")[0], monkeypatch)

    assert (await _plan_row(test_engine, plan_page.plan_job.id)).edited is None
    assert _notices(client) == ["The plan has problems to fix first."]
    assert any(
        text.endswith("may take at most 256 KiB. Shorten its longest texts.")
        for text in _texts(client)
    )


@pytest.mark.asyncio
async def test_combine_adds_and_launches_in_one_step(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (plan_page.jobs_root / str(plan_page.run_job.id) / "final_report.md").write_text("# Lit A\n")
    lit_b = await _finished_run(test_engine, plan_page, "lit-b", "# Lit B\n")
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    _click(client, _buttons(client, "Combine finished runs")[0])

    await _click_and_wait(client, _buttons(client, "Add and launch")[0], monkeypatch)

    [combined] = [job for job in await _launched(test_engine, plan_page) if job.id != lit_b.id]
    brief = RunBrief.model_validate(combined.brief)
    assert brief.run_key == "synthesis-of-the-finished-runs"
    assert [item.run_key for item in brief.inputs] == ["lit-a", "lit-b"]
    edited = (await _plan_row(test_engine, plan_page.plan_job.id)).edited
    assert edited is not None
    assert "synthesis-of-the-finished-runs" in [run["key"] for run in edited["runs"]]


@pytest.mark.asyncio
async def test_a_reference_the_job_did_not_retrieve_is_marked_in_the_plan(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
) -> None:
    proposal = plan(
        run("lit-a"),
        references=[
            {"pmid": "111", "title": "Retrieved paper", "verified": True},
            {"pmid": "222", "title": "Invented paper"},
        ],
    )
    async with AsyncSession(test_engine) as db:
        stored = (
            await db.execute(
                select(ResearchPlan).where(ResearchPlan.job_id == plan_page.plan_job.id)
            )
        ).scalar_one()
        stored.proposed = proposal.model_dump(mode="json")
        await db.commit()

    client = await _open(served_page, plan_page.reader, plan_page.plan_job.id)

    texts = _texts(client)
    assert {"Retrieved paper", "Invented paper"} <= set(texts)
    assert texts.count("not retrieved by OSAI") == 1


@pytest.mark.asyncio
async def test_the_owner_sees_what_the_plan_commits(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    assert "2 runs to launch, 6 iterations in all" in _texts(client)

    await _click_and_wait(client, _buttons(client, "Launch all ready runs")[0], monkeypatch)

    assert len(await _launched(test_engine, plan_page)) == 1
    assert "1 run to launch, 3 iterations in all" in _texts(client)
    notices = [
        data["message"] for _target, kind, data in client.outbox.messages if kind == "notify"
    ]
    assert "Launched 1 run" in notices


@pytest.mark.asyncio
async def test_the_owner_adds_a_run_saves_and_goes_back_to_osais_proposal(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    _click(client, _buttons(client, "Add run")[0])
    agent = [s for s in _elements(client, ui.select) if s.props.get("label") == "Agent"][-1]
    agent.set_value("critic")
    title = [i for i in _elements(client, ui.input) if i.props.get("label") == "Title"][-1]
    title.set_value("Critique of the evidence")
    [question] = [
        t
        for t in _elements(client, ui.textarea)
        if t.props.get("label") == "Research question" and not t.value
    ]
    question.set_value("Which claims about gut microbes and anxiety are weakest?")
    _click(client, _buttons(client, "Add")[-1])
    await _until(
        lambda: any(
            c.props.get("data-run-key") == "critique-of-the-evidence"
            for c in _elements(client, ui.card)
        ),
        "the new run's card",
    )
    # A critic reads the reports of other runs, so it must build on one before saving.
    # The new run's card is the last in the form.
    builds_on = [s for s in _elements(client, ui.select) if s.props.get("label") == "Builds on"][-1]
    builds_on.set_value(["lit-a"])

    await _click_and_wait(client, _buttons(client, "Save plan")[0], monkeypatch)

    edited = (await _plan_row(test_engine, plan_page.plan_job.id)).edited
    assert edited is not None
    [added] = [r for r in edited["runs"] if r["key"] == "critique-of-the-evidence"]
    assert (added["agent"], added["depends_on"]) == ("critic", ["lit-a"])

    _click(client, _buttons(client, "Reset to OSAI's proposal")[0])
    await _click_and_wait(client, _buttons(client, "Reset")[-1], monkeypatch)

    assert (await _plan_row(test_engine, plan_page.plan_job.id)).edited is None


@pytest.mark.asyncio
async def test_removing_a_run_updates_the_graph_and_saved_dependencies(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    _click(client, _remove_button(client, "lit-b"))
    await _until(lambda: _graph_keys(client) == ["lit-a", "synthesis"], "the updated graph")
    await _click_and_wait(client, _buttons(client, "Save plan")[0], monkeypatch)

    edited = (await _plan_row(test_engine, plan_page.plan_job.id)).edited
    assert edited is not None
    assert [(r["key"], r["depends_on"]) for r in edited["runs"]] == [
        ("lit-a", []),
        ("synthesis", ["lit-a"]),
    ]


@pytest.mark.asyncio
async def test_changing_a_runs_agent_saves_its_new_defaults(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(
            update(ResearchPlan)
            .where(ResearchPlan.job_id == plan_page.plan_job.id)
            .values(catalog=catalog(data_files=("study.csv",)).model_dump(mode="json"))
        )
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    [card] = [c for c in _elements(client, ui.card) if c.props.get("data-run-key") == "lit-b"]
    [agent] = [
        s
        for s in card.descendants()
        if isinstance(s, ui.select) and s.props.get("label") == "Agent"
    ]
    [question] = [
        t
        for t in card.descendants()
        if isinstance(t, ui.textarea) and t.label == "Research question"
    ]
    draft = "Does the duration of the study affect the outcome?"
    with client:
        question.set_value(draft)
        agent.set_value("statistician")
    assert {
        "Add execute_code",
        "Remove search_pubmed",
        "Turn hypotheses on",
        "Share uploaded data",
    } <= set(_texts(client))
    _click(client, _buttons(client, "Cancel")[-1])
    assert agent.value == "literature-scout"
    with client:
        agent.set_value("statistician")
    _click(client, _buttons(client, "Change role")[-1])
    _click(client, _buttons(client, "OSAI settings")[0])
    await _click_and_wait(client, _buttons(client, "Save plan")[0], monkeypatch)

    edited = (await _plan_row(test_engine, plan_page.plan_job.id)).edited
    assert edited is not None
    [changed] = [r for r in edited["runs"] if r["key"] == "lit-b"]
    profile = catalog().agent("statistician")
    assert profile is not None
    assert changed["research_question"] == draft
    assert changed["agent"] == profile.key
    assert changed["tools"] == profile.tools
    assert changed["use_hypotheses"] is profile.use_hypotheses
    assert changed["uses_data"] is True


@pytest.mark.asyncio
async def test_combine_requires_two_selected_reports_before_launch(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (plan_page.jobs_root / str(plan_page.run_job.id) / "final_report.md").write_text("# Lit A\n")
    lit_b = await _finished_run(test_engine, plan_page, "lit-b", "# Lit B\n")
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    _click(client, _buttons(client, "Combine finished runs")[0])
    [chosen] = [
        s for s in _elements(client, ui.select) if s.props.get("label") == "Runs to combine"
    ]
    with client:
        chosen.set_value(["lit-a"])
    await _click_and_wait(client, _buttons(client, "Add and launch")[0], monkeypatch)

    assert any("runs to combine" in message for message in _notices(client))
    assert (await _plan_row(test_engine, plan_page.plan_job.id)).edited is None
    assert [job.id for job in await _launched(test_engine, plan_page)] == [lit_b.id]


@pytest.mark.asyncio
async def test_an_incomplete_run_keeps_the_draft_open_for_correction(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
) -> None:
    client = await _open(served_page, plan_page.owner, plan_page.plan_job.id)
    _click(client, _buttons(client, "OSAI settings")[0])
    _click(client, _buttons(client, "Add run")[0])
    title = [i for i in _elements(client, ui.input) if i.props.get("label") == "Title"][-1]
    title.set_value("Follow up")
    _click(client, _buttons(client, "Add")[-1])

    assert "The run cannot be added as it is." in _notices(client)
    assert _graph_keys(client) == ["lit-a", "lit-b", "synthesis"]
    assert title.value == "Follow up"
    [question] = [
        t
        for t in _elements(client, ui.textarea)
        if t.props.get("label") == "Research question" and not t.value
    ]
    question.set_value("Which conclusions need more evidence?")
    _click(client, _buttons(client, "Add")[-1])
    await _until(lambda: "Run follow-up" in _texts(client), "the corrected run")
