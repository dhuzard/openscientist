"""Submit a real authoring job, drive its worker against an offline model, reopen as owner."""

import json
from uuid import UUID

import pytest
from sqlalchemy import update

from openscientist.database.models import Job
from openscientist.job.types import JobKind, JobStatus
from openscientist.orchestrator.discovery import run_discovery_async
from openscientist.settings import clear_settings_cache
from openscientist.skill_authoring import SkillAuthoringBrief, SkillDraftRequest
from openscientist.skill_draft_job import load_draft, start_draft
from tests.agent import fake_anthropic_api, fake_openai_api
from tests.agent.fake_anthropic_api import Say
from tests.agent.test_chat_context_budget import isolated_cli  # noqa: F401
from tests.osai.test_launch import World, world  # noqa: F401
from tests.test_skill_authoring import VALID_SKILL


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_cli")
@pytest.mark.parametrize("provider", ["anthropic", "openai"])
async def test_generate_and_reopen_owned_draft(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    brief = SkillAuthoringBrief("Audit replicate counts", "Use for grouped assays")
    reply = json.dumps({"draft_markdown": VALID_SKILL, "questions": ["Which batch?"]})
    server = fake_anthropic_api if provider == "anthropic" else fake_openai_api
    with server.serving(lambda _body: Say(reply)) as (url, api):
        monkeypatch.setenv("OPENSCIENTIST_PROVIDER", provider)
        monkeypatch.setenv("OPENSCIENTIST_LLM_PROXY_URL", url)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
        monkeypatch.setenv(
            "OPENSCIENTIST_MODEL", "claude-haiku-4-5" if provider == "anthropic" else "gpt-5.2"
        )
        clear_settings_cache()
        try:
            job_id = await start_draft(world.manager, world.owner, SkillDraftRequest(brief))
            queued = await world.manager.get_job(job_id)
            assert (
                queued and queued.status is JobStatus.QUEUED and queued.kind is JobKind.SKILL_DRAFT
            )
            assert not queued.report_regenerable
            async with world.engine.begin() as conn:
                await conn.execute(
                    update(Job).where(Job.id == UUID(job_id)).values(status="running")
                )
            outcome = await run_discovery_async(world.jobs_dir / job_id)
            assert outcome["status"] == "completed", outcome
        finally:
            clear_settings_cache()
    assert api.requests and all(not body.get("tools") for body in api.requests)
    saved_brief, generated = await load_draft(world.jobs_dir, UUID(job_id), world.owner)
    assert saved_brief == brief
    assert generated.draft_markdown == VALID_SKILL.strip()
    assert generated.questions == ("Which batch?",)
    assert not any(item.severity == "error" for item in generated.findings)
    with pytest.raises(ValueError, match="unavailable"):
        await load_draft(world.jobs_dir, UUID(job_id), world.other)


@pytest.mark.asyncio
async def test_downgrade_preserves_ledger_job_and_cancels_waiting_draft(world: World) -> None:  # noqa: F811
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import Connection, text

    from tests.test_research_plans_migration import _migration

    migration = _migration(
        Path(__file__).parents[1]
        / "src/openscientist/database/migrations/versions/2026-12-10_1700_skill_authoring_jobs.py"
    )
    job_id = await start_draft(
        world.manager,
        world.owner,
        SkillDraftRequest(SkillAuthoringBrief("Audit batches", "Tables")),
    )

    def downgrade(conn: Connection) -> None:
        transaction = conn.begin()
        try:
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
                row = conn.execute(
                    text("SELECT kind, status, is_public FROM jobs WHERE id = :job"),
                    {"job": job_id},
                ).one()
                assert tuple(row) == ("discovery", "cancelled", False)
                migration.upgrade()
        finally:
            transaction.rollback()

    async with world.engine.connect() as conn:
        await conn.run_sync(downgrade)


@pytest.mark.asyncio
async def test_skill_drafts_require_an_owner() -> None:
    from uuid import uuid4

    from openscientist.job.repository import create_job_row

    with pytest.raises(ValueError, match="need an owner"):
        await create_job_row(str(uuid4()), "Draft a skill", 1, kind=JobKind.SKILL_DRAFT)
