"""Tests for new job page helpers."""

import inspect
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import core, ui
from nicegui.client import Client
from nicegui.elements.upload_files import SmallFileUpload
from nicegui.events import GenericEventArguments, UploadEventArguments, handle_event
from nicegui.page import page
from nicegui.slot import Slot
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, Session, User
from openscientist.exceptions import BudgetExceededError
from openscientist.job.types import JobStatus
from openscientist.job_manager import JobManager
from openscientist.settings import clear_settings_cache
from openscientist.webapp_components.pages.new_job import (
    _build_upload_session_id,
    _submit_job,
    new_job_page,
)
from openscientist.webapp_components.utils.session import (
    clear_upload_storage,
    clear_uploaded_files,
    get_uploaded_files,
    upload_storage_root,
)
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row
from tests.db_outage import Forwarder
from tests.webapp.conftest import OpenBrowser, OpenPage, drain_outbox, fire_click_twice


@pytest_asyncio.fixture
async def signed_in_job_user(test_engine: AsyncEngine) -> AsyncIterator[tuple[User, str]]:
    """An approved non-admin with a live session, committed."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"submit-{uuid4().hex}@page.test", name="Submitter", is_approved=True)
        db.add(user)
        await db.flush()
        login, login_token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield user, login_token
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id == user.id))
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


@pytest_asyncio.fixture
async def new_job_browser(
    database: Forwarder,
    test_engine: AsyncEngine,
    signed_in_job_user: tuple[User, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[SimulatedBrowser]:
    # Leave submissions queued, so no worker starts and no model is called.
    await set_admin_settings_row(test_engine, max_concurrent_jobs=0, osai_enabled=True)
    monkeypatch.setattr(web_app._state, "job_manager", JobManager(jobs_dir=tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unused")
    clear_settings_cache()
    try:
        async with user_simulation(root=new_job_page) as browser:
            browser.http_client.cookies.set("session_token", signed_in_job_user[1])
            try:
                yield browser
            finally:
                clear_upload_storage()
    finally:
        clear_settings_cache()
        await reset_admin_settings_row(test_engine)


async def test_simple_discovery_without_osai(
    new_job_browser: SimulatedBrowser,
    signed_in_job_user: tuple[User, str],
    test_engine: AsyncEngine,
) -> None:
    await set_admin_settings_row(test_engine, max_concurrent_jobs=0, max_iterations=1)
    browser = new_job_browser
    await browser.open("/")
    await browser.should_not_see("Work with OSAI")
    await browser.should_not_see(ui.number)
    await browser.should_not_see("Hypothesis Generation")
    await browser.should_see("Autonomous · Up to 1 iteration")
    browser.find(ui.textarea).type("Why do corals bleach?")
    browser.find("Start Discovery").click()
    await browser.should_see("created and started!", retries=100)
    async with AsyncSession(test_engine) as db:
        job = (await db.scalars(select(Job).where(Job.owner_id == signed_in_job_user[0].id))).one()
    assert job.research_question == "Why do corals bleach?"
    assert job.status == JobStatus.QUEUED.value
    assert job.max_iterations == 1
    assert job.investigation_mode == "autonomous"
    assert not job.use_hypotheses


async def test_discovery_draft_survives_collapsing_settings_and_changing_mode(
    new_job_browser: SimulatedBrowser,
    signed_in_job_user: tuple[User, str],
    test_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    browser = new_job_browser
    await browser.open("/")
    await browser.should_see("Autonomous · Up to 10 iterations")
    browser.find(ui.textarea).type("Why do corals bleach?")
    [upload] = browser.find(ui.upload).elements
    response = await browser.http_client.post(
        upload.props["url"], files={"file": ("sites.csv", b"depth\n4\n", "text/csv")}
    )
    assert response.status_code == 200
    await browser.should_see("Uploaded:", retries=50)
    browser.find("Discovery settings").click()
    timeout = "Feedback pauses end automatically after 15 minutes."
    await browser.should_not_see(timeout)
    browser.find("Hypothesis Generation").click()
    browser.find("Coinvestigate Mode").click()
    await browser.should_see(timeout)
    browser.find(ui.number).clear()
    await browser.should_see("Check iteration limit")
    await browser.should_not_see(timeout)
    browser.find(ui.number).type("4")
    await browser.should_see(timeout)
    browser.find("Discovery settings").click()
    await browser.should_not_see(ui.number)
    summary = (
        "Coinvestigate · Up to 4 iterations · May pause between iterations for feedback"
        " · Hypothesis generation"
    )
    await browser.should_see(summary)
    [mode] = browser.find(ui.toggle).elements
    with browser:
        mode.value = "osai"
    await browser.should_see("Start OSAI")
    await browser.should_not_see("Discovery settings")
    await browser.should_not_see(summary)
    await browser.should_see("Why do corals bleach?")
    with browser:
        mode.value = "discovery"
    await browser.should_see(summary)
    browser.find("Start Discovery").click()
    await browser.should_see("created and started!", retries=100)
    async with AsyncSession(test_engine) as db:
        job = (await db.scalars(select(Job).where(Job.owner_id == signed_in_job_user[0].id))).one()
    assert job.research_question == "Why do corals bleach?"
    assert job.max_iterations == 4
    assert job.investigation_mode == "coinvestigate"
    assert job.use_hypotheses
    assert (tmp_path / str(job.id) / "data" / "sites.csv").read_bytes() == b"depth\n4\n"


async def test_coinvestigate_shows_no_pause_when_the_admin_cap_is_one(
    new_job_browser: SimulatedBrowser,
    signed_in_job_user: tuple[User, str],
    test_engine: AsyncEngine,
) -> None:
    await set_admin_settings_row(
        test_engine, max_concurrent_jobs=0, max_iterations=1, osai_enabled=True
    )
    browser = new_job_browser
    await browser.open("/")
    await browser.should_see("Autonomous · Up to 1 iteration")
    await browser.should_not_see("No feedback pause")
    browser.find("Discovery settings").click()
    browser.find("Coinvestigate Mode").click()
    await browser.should_not_see("Feedback pauses end automatically after 15 minutes.")
    browser.find("Discovery settings").click()
    await browser.should_see("Coinvestigate · Up to 1 iteration · No feedback pause")
    browser.find(ui.textarea).type("Why do corals bleach?")
    browser.find("Start Discovery").click()
    await browser.should_see("created and started!", retries=100)
    async with AsyncSession(test_engine) as db:
        job = (await db.scalars(select(Job).where(Job.owner_id == signed_in_job_user[0].id))).one()
    assert job.max_iterations == 1
    assert job.investigation_mode == "coinvestigate"


async def test_submit_reveals_and_focuses_invalid_discovery_setting(
    new_job_browser: SimulatedBrowser,
) -> None:
    browser = new_job_browser
    client = await browser.open("/")
    browser.find(ui.textarea).type("Why do corals bleach?")
    browser.find("Discovery settings").click()
    [iterations] = browser.find(ui.number).clear().elements
    browser.find("Discovery settings").click()
    await browser.should_not_see(ui.number)
    browser.find("Start Discovery").click()
    await browser.should_see(ui.number)
    assert iterations.error
    await drain_outbox(client)
    assert any(
        kind == "run_javascript" and f'runMethod({iterations.id}, "focus"' in data["code"]
        for _, _, (_, kind, data) in client.outbox.message_history
    )


async def test_new_admin_cap_reveals_setting_and_allows_correction(
    new_job_browser: SimulatedBrowser,
    test_engine: AsyncEngine,
) -> None:
    browser = new_job_browser
    await browser.open("/")
    browser.find(ui.textarea).type("Why do corals bleach?")
    await set_admin_settings_row(test_engine, max_concurrent_jobs=0, max_iterations=1)
    browser.find("Start Discovery").click()
    await browser.should_see("A job may run at most 1", retries=50)
    [iterations] = browser.find(ui.number).elements
    assert iterations.min == iterations.max == 1
    browser.find(ui.number).clear().type("1")
    browser.find("Start Discovery").click()
    await browser.should_see("created and started!", retries=100)


def _upload_event(name: str, size_bytes: int, client: Client) -> UploadEventArguments:
    with client:
        upload = ui.upload()
    return UploadEventArguments(
        sender=upload,
        client=client,
        file=SmallFileUpload(name, "text/csv", b"x" * size_bytes),
    )


@pytest.fixture
def script_page_between_requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(core, "script_client", Client(page("/")).__enter__())
    try:
        yield
        with Client(page("/")) as client:
            client.delete()
    finally:
        Slot.get_stack().pop()
        Slot.prune_stack()
        if core.script_client is not None:
            core.script_client.delete()


def test_build_upload_session_id_uses_user_and_client_id():
    """Upload session IDs should be scoped by user and websocket client."""
    client = SimpleNamespace(id="client-abc")
    session_id = _build_upload_session_id("user-123", client)
    assert session_id == "user-123:client-abc"


def test_build_upload_session_id_handles_missing_user_with_anonymous_prefix():
    """Anonymous fallback should still include client identity."""
    client = SimpleNamespace(id="client-xyz")
    session_id = _build_upload_session_id(None, client)
    assert session_id == "anonymous:client-xyz"


def test_submit_job_has_use_hypotheses_parameter():
    """_submit_job must accept use_hypotheses so the form toggle is wired in."""
    sig = inspect.signature(_submit_job)
    assert "use_hypotheses" in sig.parameters


def test_submit_job_has_coinvestigate_mode_at_top_level():
    """coinvestigate_mode must be a top-level parameter of _submit_job."""
    sig = inspect.signature(_submit_job)
    assert "coinvestigate_mode" in sig.parameters


class _RecordingJobManager:
    """A job manager that records its create_job calls without creating jobs."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def create_job(self, **kwargs: object) -> None:
        self.calls.append(kwargs)


@pytest.mark.asyncio
async def test_submit_job_creates_the_job_and_opens_its_page(
    database: Forwarder,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
) -> None:
    """Submitting a question creates the job for the user the session still
    belongs to and navigates them to the job's page."""
    user, token = signed_in_job_user
    recorder = _RecordingJobManager()

    class _Form:
        question: ui.textarea
        max_iterations: ui.number
        use_hypotheses: ui.switch
        coinvestigate_mode: ui.switch

    form = _Form()

    async def build() -> None:
        question = ui.textarea()
        question.value = "  Why do corals bleach?  "
        form.question = question
        form.max_iterations = ui.number(value=12)
        form.use_hypotheses = ui.switch(value=True)
        form.coinvestigate_mode = ui.switch(value=False)

    client = await signed_in_page(token, build)
    with client:
        await _submit_job(
            job_manager=recorder,
            session_id=f"{user.id}:success-test",
            research_question=form.question,
            max_iterations=form.max_iterations,
            use_hypotheses=form.use_hypotheses,
            coinvestigate_mode=form.coinvestigate_mode,
        )

    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["research_question"] == "Why do corals bleach?"
    assert call["data_files"] == []
    assert call["max_iterations"] == 12
    assert call["use_hypotheses"] is True
    assert call["auto_start"] is True
    assert call["investigation_mode"] == "autonomous"
    assert call["owner_id"] == str(user.id)
    opened = [data for _target, kind, data in client.outbox.messages if kind == "open"]
    assert opened == [{"path": f"/job/{call['job_id']}", "new_tab": False}]


class _RefusingJobManager:
    """A job manager whose project has reached its monthly spend limit."""

    async def create_job(self, **kwargs: object) -> None:
        raise BudgetExceededError(
            "Project monthly spend limit of $50.00 reached: the project has spent $51.20."
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [False, True])
async def test_a_refused_job_names_its_limit_amount_only_where_costs_are_shown(
    database: Forwarder,
    test_engine: AsyncEngine,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
    visible: bool,
) -> None:
    user, token = signed_in_job_user
    await set_admin_settings_row(test_engine, show_job_costs=visible)
    try:
        fields: dict[str, ui.element] = {}

        async def build() -> None:
            fields["question"] = ui.textarea(value="Why do corals bleach?")
            fields["max_iterations"] = ui.number(value=5)
            fields["use_hypotheses"] = ui.switch(value=False)
            fields["coinvestigate_mode"] = ui.switch(value=False)

        client = await signed_in_page(token, build)
        with client:
            await _submit_job(
                job_manager=_RefusingJobManager(),
                session_id=f"{user.id}:refused-test",
                research_question=fields["question"],  # type: ignore[arg-type]
                max_iterations=fields["max_iterations"],  # type: ignore[arg-type]
                use_hypotheses=fields["use_hypotheses"],  # type: ignore[arg-type]
                coinvestigate_mode=fields["coinvestigate_mode"],  # type: ignore[arg-type]
            )
    finally:
        await reset_admin_settings_row(test_engine)
    notices = [str(data) for _target, kind, data in client.outbox.messages if kind == "notify"]
    assert any("monthly" in notice for notice in notices)
    assert any("$50.00" in notice for notice in notices) is visible


@pytest.mark.asyncio
async def test_a_double_click_submits_exactly_one_job(
    database: Forwarder,
    test_engine: AsyncEngine,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two clicks racing on the event loop create exactly one job, the way
    a double-clicked Start Discovery button would in a browser."""
    from openscientist import web_app
    from openscientist.job_manager import JobManager
    from openscientist.webapp_components.pages import new_job

    user, token = signed_in_job_user
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(manager, "_run_job", lambda job_id, run_mode="discovery": None)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: manager)
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))

    client = await signed_in_page(token, new_job.new_job_page)
    question = next(e for e in client.layout.descendants() if isinstance(e, ui.textarea))
    question.value = "Why do corals bleach when the water warms?"
    button = next(
        e
        for e in client.layout.descendants()
        if isinstance(e, ui.button) and e.text == "Start Discovery"
    )

    await fire_click_twice(button, client, monkeypatch)

    async with AsyncSession(test_engine) as db:
        rows = (await db.execute(select(Job).where(Job.owner_id == user.id))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == JobStatus.PENDING.value
    opened = [data for _target, kind, data in client.outbox.messages if kind == "open"]
    assert opened == [{"path": f"/job/{rows[0].id}", "new_tab": False}]


async def test_an_upload_over_the_rows_size_limit_is_rejected(
    test_engine: AsyncEngine,
    browser_client: OpenBrowser,
) -> None:
    """An upload over the row's max_file_size_mb is not recorded, is not saved,
    and the user is told the limit."""
    from openscientist.webapp_components.pages import new_job

    await set_admin_settings_row(test_engine, max_file_size_mb=1)
    session_id = "limit-reject:client-1"
    event = _upload_event("big.csv", 2 * 1024 * 1024, await browser_client(None))
    with patch.object(new_job, "ui") as mock_ui:
        await new_job._handle_upload(event, session_id)
    assert get_uploaded_files(session_id) == []
    assert not upload_storage_root().exists()
    assert mock_ui.notify.call_args.args[0] == "big.csv exceeds the maximum file size of 1 MB"
    assert mock_ui.notify.call_args.kwargs["type"] == "negative"


async def test_an_upload_under_the_rows_size_limit_is_recorded(
    test_engine: AsyncEngine,
    browser_client: OpenBrowser,
) -> None:
    """An upload under the row's limit is saved and recorded for the job."""
    from openscientist.webapp_components.pages import new_job

    await set_admin_settings_row(test_engine, max_file_size_mb=1)
    session_id = "limit-accept:client-1"
    event = _upload_event("small.csv", 1024, await browser_client(None))
    with patch.object(new_job, "ui") as mock_ui:
        await new_job._handle_upload(event, session_id)
    try:
        files = get_uploaded_files(session_id)
        assert [file["name"] for file in files] == ["small.csv"]
        assert files[0]["path"].read_bytes() == b"x" * 1024
        assert mock_ui.notify.call_args.kwargs["type"] == "positive"
    finally:
        clear_uploaded_files(session_id)


async def test_a_pending_account_gets_the_approval_notice_instead_of_the_form(
    test_engine: AsyncEngine,
    database: Forwarder,
    signed_in_page: OpenPage,
    monkeypatch: pytest.MonkeyPatch,
    script_page_between_requests: None,
) -> None:
    from openscientist import web_app
    from openscientist.webapp_components.pages import new_job

    monkeypatch.setattr(web_app, "get_job_manager", lambda: object())
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        pending = User(
            email=f"pending-{uuid4().hex}@page.test",
            name="Pending",
            created_at=datetime.now(UTC) - timedelta(days=2),
        )
        db.add(pending)
        await db.flush()
        login, token = Session.issue(
            user_id=pending.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    await set_admin_settings_row(test_engine)
    try:
        client = await signed_in_page(token, new_job.new_job_page)
        labels = [e.text for e in client.elements.values() if isinstance(e, ui.label)]
        buttons = [e.text for e in client.elements.values() if isinstance(e, ui.button)]
        assert "Your account is awaiting approval" in labels
        assert "You have been waiting for 2 days." in labels
        assert "Back to Jobs" in buttons
        assert not any(isinstance(e, ui.textarea) for e in client.elements.values())
    finally:
        await reset_admin_settings_row(test_engine)
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(User).where(User.id == pending.id))
            await db.commit()


async def test_the_page_shows_the_rows_file_size_limit(
    test_engine: AsyncEngine,
    database: Forwarder,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
    monkeypatch: pytest.MonkeyPatch,
    script_page_between_requests: None,
) -> None:
    """The uploader displays and enforces the admin row's per-file limit."""
    from openscientist import web_app
    from openscientist.webapp_components.pages import new_job

    await set_admin_settings_row(test_engine, max_file_size_mb=250)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: object())
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    _, token = signed_in_job_user

    try:
        client = await signed_in_page(token, new_job.new_job_page)
        upload = next(
            element for element in client.elements.values() if isinstance(element, ui.upload)
        )
        assert upload.props["label"] == "Upload Data Files (Optional - Max 250 MB per file)"
        assert upload.props["max-file-size"] == 250 * 1024 * 1024
        assert "max-total-size" not in upload.props
        assert upload.props["max-files"] == 100
        assert upload.props[":field-name"] == "file => encodeURIComponent(file.__key)"
        listener = next(
            listener for listener in upload._event_listeners.values() if listener.type == "rejected"
        )
        with client, patch.object(ui, "notify") as notify:
            handle_event(
                listener.handler, GenericEventArguments(sender=upload, client=client, args={})
            )
        assert "up to 250 MB per file" in notify.call_args.args[0]
        assert sum(isinstance(element, ui.textarea) for element in client.elements.values()) == 1
    finally:
        await reset_admin_settings_row(test_engine)


async def test_the_form_refuses_more_iterations_than_the_rows_cap(
    test_engine: AsyncEngine,
    database: Forwarder,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script_page_between_requests: None,
) -> None:
    """The iterations box stops at the admin row's cap, and a value over it is
    refused with the cap named instead of creating a job."""
    from openscientist import web_app
    from openscientist.job_manager import JobManager
    from openscientist.webapp_components.pages import new_job

    user, token = signed_in_job_user
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(manager, "_run_job", lambda job_id, run_mode="discovery": None)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: manager)
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    await set_admin_settings_row(test_engine, max_iterations=4)
    try:
        client = await signed_in_page(token, new_job.new_job_page)
        iterations = next(e for e in client.elements.values() if isinstance(e, ui.number))
        assert iterations.props["max"] == 4
        assert iterations.value == 4

        question = next(e for e in client.elements.values() if isinstance(e, ui.textarea))
        question.value = "Why do corals bleach when the water warms?"
        iterations.value = 9
        switches = [e for e in client.elements.values() if isinstance(e, ui.switch)]
        with client, patch.object(ui, "notify") as notify:
            await _submit_job(
                job_manager=manager,
                session_id=f"{user.id}:cap-test",
                research_question=question,
                max_iterations=iterations,
                use_hypotheses=switches[0],
                coinvestigate_mode=switches[1],
            )
    finally:
        await reset_admin_settings_row(test_engine)

    assert (
        notify.call_args.args[0] == "A job may run at most 4 iterations, and this one asks for 9."
    )
    assert notify.call_args.kwargs["type"] == "negative"
    async with AsyncSession(test_engine) as db:
        assert (await db.execute(select(Job).where(Job.owner_id == user.id))).first() is None
