"""Owner discovery controls through the authenticated jobs API."""

from uuid import UUID

import pytest
from sqlalchemy import insert, select, update

from openscientist.database.models import Job, JobShare, User
from tests.osai.test_launch import World, world
from tests.osai.test_plans_api import _client

__all__ = ["world"]


async def _job(world: World, **fields: object) -> UUID:
    async with world.engine.begin() as conn:
        return (
            await conn.execute(
                insert(Job)
                .values(
                    owner_id=world.owner,
                    research_question="Compare the observed outcomes",
                    **fields,
                )
                .returning(Job.id)
            )
        ).scalar_one()


@pytest.mark.parametrize("route", ["pause", "resume", "iterations", "stop-and-report"])
async def test_controls_require_ownership_and_a_discovery_job(world: World, route: str) -> None:
    job_id = await _job(world, status="running")
    plan_id = await _job(world, status="running", kind="plan")
    method = "PATCH" if route == "iterations" else "POST"
    body = {"max_iterations": 2} if route == "iterations" else None
    async with _client(world, world.other) as client:
        url = f"/api/v1/jobs/{job_id}/{route}"
        assert (await client.request(method, url, json=body)).status_code == 404
        async with world.engine.begin() as conn:
            await conn.execute(
                insert(JobShare).values(
                    job_id=job_id, shared_with_user_id=world.other, permission_level="edit"
                )
            )
        assert (await client.request(method, url, json=body)).status_code == 403
    async with _client(world, world.owner) as client:
        res = await client.request(method, f"/api/v1/jobs/{plan_id}/{route}", json=body)
        assert res.status_code == 400
        assert "discovery" in res.json()["detail"].lower()


async def test_iteration_control_persists_a_decrease_and_rejects_an_increase(world: World) -> None:
    job_id = await _job(world, status="queued", current_iteration=1, max_iterations=5)
    async with _client(world, world.owner) as client:
        url = f"/api/v1/jobs/{job_id}/iterations"
        response = await client.patch(url, json={"max_iterations": 3})
        assert response.status_code == 200, response.text
        assert response.json() == {"current_iteration": 1, "max_iterations": 3}
        assert (await client.patch(url, json={"max_iterations": 4})).status_code == 400
    async with world.engine.connect() as conn:
        assert await conn.scalar(select(Job.max_iterations).where(Job.id == job_id)) == 3


async def test_pause_resume_and_early_report_use_the_job_queue(world: World) -> None:
    resume = await _job(world, status="running", current_iteration=2)
    report = await _job(world, status="awaiting_feedback", current_iteration=3)
    async with _client(world, world.owner) as client:
        for job_id in (resume, report):
            url = f"/api/v1/jobs/{job_id}"
            assert (await client.post(f"{url}/pause")).status_code == 204
            assert (await client.get(f"{url}/status")).json()["status"] == "paused"
        assert (await client.post(f"/api/v1/jobs/{resume}/resume")).status_code == 204
        assert (await client.post(f"/api/v1/jobs/{report}/stop-and-report")).status_code == 204
    async with world.engine.connect() as conn:
        for job_id, early_report in ((resume, False), (report, True)):
            row = (
                await conn.execute(
                    select(Job.status, Job.early_report_requested).where(Job.id == job_id)
                )
            ).one()
            assert tuple(row) == ("queued", early_report)


@pytest.mark.parametrize("route", ["resume", "stop-and-report"])
async def test_revoked_approval_blocks_work_from_an_existing_job(world: World, route: str) -> None:
    job_id = await _job(world, status="paused")
    async with world.engine.begin() as conn:
        await conn.execute(update(User).where(User.id == world.owner).values(is_approved=False))
    async with _client(world, world.owner) as client:
        assert (await client.post(f"/api/v1/jobs/{job_id}/{route}")).status_code == 403
    async with world.engine.connect() as conn:
        assert await conn.scalar(select(Job.status).where(Job.id == job_id)) == "paused"
