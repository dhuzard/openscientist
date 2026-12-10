"""Owner controls on the discovery job page, including a session revoked while open."""

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from openscientist.database.models import Job, Session
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage
from tests.webapp.test_osai_pages import (
    PlanPage,
    _buttons,
    _click,
    _click_and_wait,
    _notices,
    _open,
    plan_page,
)

__all__ = ["plan_page"]


@pytest.mark.asyncio
async def test_run_controls_follow_live_owner_session(
    database: Forwarder,
    plan_page: PlanPage,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = plan_page.run_job.id
    async with test_engine.begin() as conn:
        await conn.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(status="running", current_iteration=2, max_iterations=5)
        )
    reader = await _open(served_page, plan_page.stranger, job_id)
    for label in ("Pause", "Resume", "Reduce iterations", "Stop and report"):
        assert not _buttons(reader, label)
    owner = await _open(served_page, plan_page.owner, job_id)
    assert _buttons(owner, "Pause")
    assert _buttons(owner, "Stop and report")
    assert not _buttons(owner, "Resume")
    _click(owner, _buttons(owner, "Reduce iterations")[0])
    await _click_and_wait(owner, _buttons(owner, "Apply limit")[0], monkeypatch)
    async with test_engine.begin() as conn:
        assert await conn.scalar(select(Job.max_iterations).where(Job.id == job_id)) == 4
        await conn.execute(delete(Session).where(Session.user_id == plan_page.owner.user.id))
    await _click_and_wait(owner, _buttons(owner, "Pause")[0], monkeypatch)
    assert "Your session changed. Please sign in again." in _notices(owner)
    async with test_engine.connect() as conn:
        assert await conn.scalar(select(Job.status).where(Job.id == job_id)) == "running"
