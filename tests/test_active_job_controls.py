"""Owner controls on real discovery and plan rows, with the scheduler held at zero slots."""

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, delete, insert, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from openscientist.database.models import Job, User
from openscientist.job.repository import get_job
from openscientist.job_manager import JobManager
from openscientist.orchestrator.discovery import (
    _build_and_prepare_executor,
    _load_runtime_context,
    _run_primary_discovery_loop,
)
from openscientist.orchestrator.iteration import advance_discovery_iteration
from openscientist.settings import clear_settings_cache
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row
from tests.agent.fake_anthropic_api import Say, serving
from tests.agent.test_chat_context_budget import isolated_cli  # noqa: F401

Controls = tuple[JobManager, str, UUID]


async def _row(job_id: str) -> Job:
    row = await get_job(job_id)
    assert row is not None
    return row


@pytest_asyncio.fixture
async def controls(test_engine: AsyncEngine, tmp_path: Path) -> AsyncIterator[Controls]:
    await set_admin_settings_row(test_engine, max_concurrent_jobs=0)
    owner = uuid4()
    job = uuid4()
    async with test_engine.begin() as conn:
        await conn.execute(
            insert(User).values(id=owner, name="Owner", email=f"{owner}@test.org", is_approved=True)
        )
        await conn.execute(
            insert(Job).values(
                id=job,
                owner_id=owner,
                research_question="A question?",
                status="running",
                current_iteration=3,
                max_iterations=6,
            )
        )
    try:
        yield JobManager(tmp_path), str(job), owner
    finally:
        async with test_engine.begin() as conn:
            await conn.execute(delete(Job).where(Job.id == job))
            await conn.execute(delete(User).where(User.id == owner))
        await reset_admin_settings_row(test_engine)


@pytest.mark.asyncio
async def test_pause_resume_and_reduce_at_the_unfinished_iteration(controls: Controls) -> None:
    manager, job, owner = controls
    await manager.pause_job(job, owner)
    row = await _row(job)
    assert (row.status, row.resume_iteration) == ("paused", 3)
    with pytest.raises(ValueError):
        await manager.update_iteration_limit(job, 2, owner)
    assert await manager.update_iteration_limit(job, 4, owner) == (3, 4)
    await manager.resume_job(job, owner)
    row = await _row(job)
    assert (row.status, row.resume_iteration, row.max_iterations) == ("queued", 3, 4)
    await manager.cancel_job(job)
    assert (await _row(job)).resume_iteration is None


@pytest.mark.asyncio
async def test_early_report_is_queued_as_report_only(controls: Controls) -> None:
    manager, job, owner = controls
    await manager.stop_and_generate_report(job, owner)
    row = await _row(job)
    assert row.status == "queued" and row.early_report_requested
    with pytest.raises(ValueError):
        await manager.update_iteration_limit(job, 4, owner)


@pytest.mark.asyncio
async def test_controls_require_an_owned_discovery_job(
    controls: Controls, test_engine: AsyncEngine
) -> None:
    manager, job, owner = controls
    with pytest.raises(ValueError):
        await manager.pause_job(job, uuid4())
    async with test_engine.begin() as conn:
        await conn.execute(update(Job).where(Job.owner_id == owner).values(kind="plan"))
    with pytest.raises(ValueError):
        await manager.pause_job(job, owner)
    assert (await _row(job)).status == "running"


@pytest.mark.asyncio
async def test_revoked_owner_may_pause_but_cannot_restart(
    controls: Controls, test_engine: AsyncEngine
) -> None:
    manager, job, owner = controls
    async with test_engine.begin() as conn:
        await conn.execute(update(User).where(User.id == owner).values(is_approved=False))
    await manager.pause_job(job, owner)
    with pytest.raises(ValueError):
        await manager.resume_job(job, owner)
    with pytest.raises(ValueError):
        await manager.stop_and_generate_report(job, owner)
    assert (await _row(job)).status == "paused"


@pytest.mark.asyncio
async def test_report_worker_waits_for_discovery_cleanup(
    controls: Controls, test_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record the launcher's boundary while the real queue, workers and DB do the handoff."""
    manager, job_id, owner = controls
    await set_admin_settings_row(test_engine, max_concurrent_jobs=1)
    async with test_engine.begin() as conn:
        await conn.execute(update(Job).where(Job.owner_id == owner).values(status="pending"))
    discovery = threading.Event()
    report = threading.Event()
    calls: list[str] = []

    class RecordingRunner:
        def launch(self, job_id: str, job_dir: Path, *, run_mode: str) -> None:
            calls.append(run_mode)
            (report if run_mode == "report_only" else discovery).set()

        def cleanup(self, job_id: str, *, log_dir: Path) -> None:
            calls.append("cleanup")

        def get_exit_code(self, job_id: str) -> None:
            return None

        def stop(self, job_id: str) -> None:
            pass

    monkeypatch.setattr("openscientist.job_container.runner.JobContainerRunner", RecordingRunner)
    await asyncio.to_thread(manager.start_job, job_id)
    try:
        assert await asyncio.to_thread(discovery.wait, 8)
        await manager.stop_and_generate_report(job_id, owner)
        assert await asyncio.to_thread(report.wait, 8)
        assert calls == ["discovery", "cleanup", "report_only"]
        assert (await _row(job_id)).status == "generating_report"
    finally:
        worker = manager._running_jobs.get(job_id)
        await manager.cancel_job(job_id)
        if worker:
            manager._wake_worker(job_id)
            await asyncio.to_thread(worker.join, 8)
            assert not worker.is_alive()


@pytest.mark.asyncio
async def test_iteration_checkpoint_obeys_reduced_limit_and_pause(controls: Controls) -> None:
    manager, job_id, owner = controls
    assert await manager.update_iteration_limit(job_id, 4, owner) == (3, 4)
    assert await advance_discovery_iteration(job_id, 3)
    assert not await advance_discovery_iteration(job_id, 4)
    await manager.pause_job(job_id, owner)
    assert not await advance_discovery_iteration(job_id, 3)
    assert (await _row(job_id)).resume_iteration == 4


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_cli")
async def test_resumed_harness_runs_only_the_saved_iteration(
    controls: Controls, test_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, job_id, owner = controls
    await manager.pause_job(job_id, owner)
    await manager.update_iteration_limit(job_id, 3, owner)
    await manager.resume_job(job_id, owner)
    async with test_engine.begin() as conn:
        await conn.execute(update(Job).where(Job.owner_id == owner).values(status="running"))
    job_dir = manager.jobs_dir / job_id
    provenance = job_dir / "provenance"
    provenance.mkdir(parents=True)
    log = job_dir / "discovery.log"
    log.write_text("Earlier turns\n")
    with serving(lambda _body: Say("Reviewed the persisted result.")) as (url, api):
        monkeypatch.setenv("OPENSCIENTIST_PROVIDER", "anthropic")
        monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
        clear_settings_cache()
        runtime = await _load_runtime_context(job_dir)
        agent = await _build_and_prepare_executor(job_dir, runtime)
        try:
            async with asyncio.timeout(90):
                await _run_primary_discovery_loop(
                    executor=agent,
                    job_dir=job_dir,
                    runtime=runtime,
                    provenance_dir=provenance,
                    log_file=log,
                )
        finally:
            await agent.shutdown()
            clear_settings_cache()
    assert any("# Iteration 3 of 3" in json.dumps(call) for call in api.requests)
    assert log.read_text().startswith("Earlier turns\n=== Iteration 3 ===")
    assert len(list(provenance.glob("iter*_transcript*"))) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "iteration", "expected"),
    [
        ("paused", 0, 1),
        ("paused", 3, 3),
        ("queued", 3, 3),
        ("pending", 2, 2),
        ("queued", 1, None),
        ("completed", 3, None),
    ],
)
async def test_migration_recovers_legacy_paused_iteration(
    controls: Controls,
    test_engine: AsyncEngine,
    status: str,
    iteration: int,
    expected: int | None,
) -> None:
    """The fork's paused status and current_iteration survive drop_draft_schema."""
    _, job_id, _ = controls
    scripts = ScriptDirectory.from_config(Config(str(Path(__file__).parents[1] / "alembic.ini")))
    revision = scripts.get_revision("active_job_controls")
    assert revision is not None

    def migrate(conn: Connection) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            revision.module.downgrade()
            conn.execute(
                text(
                    "UPDATE jobs SET status = :status, current_iteration = :iteration WHERE id = :id"
                ),
                {"id": job_id, "status": status, "iteration": iteration},
            )
            conn.execute(text("SET LOCAL ROLE openscientist_owner"))
            revision.module.upgrade()
            conn.execute(text("RESET ROLE"))
            assert (
                conn.scalar(
                    text("SELECT discovery_resume_iteration FROM jobs WHERE id = :id"),
                    {"id": job_id},
                )
                == expected
            )

    async with test_engine.connect() as conn:
        async with conn.begin() as tx:
            await conn.run_sync(migrate)
            await tx.rollback()
