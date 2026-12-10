"""Skill records follow the materialized workspace bytes across job lifetimes."""

import json
from contextlib import asynccontextmanager
from hashlib import sha256
from zipfile import ZipFile

import pytest

from openscientist.agent.base import AgentConfig
from openscientist.agent.claude_code_agent import ClaudeCodeAgent
from openscientist.agent.codex_agent import CodexAgent
from openscientist.agent.omp_agent import OmpAgent
from openscientist.artifact_packager import artifact_file, create_artifacts_zip_file
from openscientist.database.models import Job, Skill, SkillSource
from openscientist.skill_ingestion import LocalSkillIngester
from openscientist.skill_provenance import ANCHOR, EXPECTED, MANIFEST, VERIFICATION, materialize
from tests.helpers import StubClaudeProvider, StubCodexProvider


async def test_registry_update_creates_new_job_snapshot(tmp_path, db_session, monkeypatch):
    source = SkillSource(name="Synthetic fixture", source_type="local", path=str(tmp_path / "src"))
    db_session.add(source)
    await db_session.commit()
    skill_file = tmp_path / "src" / "labels" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    for category, slug in (("domain", "unselected"), ("workflow", "method")):
        file = tmp_path / "src" / slug / "SKILL.md"
        file.parent.mkdir()
        file.write_text(f"---\nname: Fixture\ncategory: {category}\nslug: {slug}\n---\nFixture")

    @asynccontextmanager
    async def current_session(**kwargs):
        yield db_session

    monkeypatch.setattr("openscientist.database.session.async_session_local", current_session)
    jobs = []
    for version in (1, 2):
        data = f"---\r\nname: Labels\r\ncategory: fixture\r\n---\r\nRelease {version}\r\n".encode()
        skill_file.write_bytes(data)
        await LocalSkillIngester().sync_source(db_session, source)
        job = Job(research_question="Fixture", version_info={EXPECTED: "true"}, current_iteration=1)
        db_session.add(job)
        await db_session.commit()
        directory = tmp_path / str(job.id)
        directory.mkdir()
        agent = CodexAgent(
            AgentConfig(
                job_dir=directory, verify_job_skills=True, skill_keys=frozenset({"fixture--labels"})
            ),
            StubCodexProvider(),
        )
        await agent.prepare_job_workspace()
        raw = (directory / MANIFEST).read_bytes()
        assert job.version_info[ANCHOR] == sha256(raw).hexdigest()
        record = next(s for s in json.loads(raw)["skills"] if s["category"] == "fixture")
        assert record["version"] == version
        assert record["ingestion_sha256"] == sha256(data).hexdigest()
        assert record["source_revision"] == "unknown"
        assert record["source_id"] == str(source.id)
        assert record["source_path"] == "labels/SKILL.md"
        assert (
            sha256((directory / record["rendered_path"]).read_bytes()).hexdigest()
            == record["rendered_sha256"]
        )
        jobs.append((job, agent, directory, raw, record))
    first, agent, directory, original, record = jobs[0]
    assert json.loads(original)["selection"] == "plan_selection_plus_workflow"
    assert json.loads(original)["requested_keys"] == ["fixture--labels"]
    assert all(s["category"] in ("workflow", "fixture") for s in json.loads(original)["skills"])
    assert ("workflow", "method") in {
        (s["category"], s["slug"]) for s in json.loads(original)["skills"]
    }
    assert record["database_id"] == jobs[1][-1]["database_id"]
    await agent.prepare_job_workspace()
    assert (directory / MANIFEST).read_bytes() == original
    (directory / record["rendered_path"]).write_text("changed")
    with pytest.raises(ValueError, match="Rendered skill hash mismatch"):
        await agent.prepare_job_workspace()
    archive = tmp_path / "changed.zip"
    create_artifacts_zip_file(directory, archive, str(first.id), first.version_info)
    with ZipFile(archive) as z:
        assert json.loads(z.read(VERIFICATION))["status"] == "mismatch"
        assert MANIFEST not in z.namelist()
        assert record["artifact_path"] not in z.namelist()
        assert record["rendered_path"] not in z.namelist()


@pytest.mark.parametrize(
    "driver,provider",
    [
        (ClaudeCodeAgent, StubClaudeProvider),
        (CodexAgent, StubCodexProvider),
        (OmpAgent, StubClaudeProvider),
    ],
)
def test_download_rehashes_actual_backend_bytes(tmp_path, driver, provider):
    job_dir = tmp_path / "job-123"
    job_dir.mkdir()
    agent = driver(AgentConfig(job_dir=job_dir), provider())
    skill = Skill(name="Evidence", category="fixture", slug="label", content="Use `execute_code`.")
    digest = materialize(job_dir, agent.backend.value, [skill], agent._write_skill)
    archive = tmp_path / "verified.zip"
    create_artifacts_zip_file(job_dir, archive, job_dir.name, {ANCHOR: digest})
    with ZipFile(archive) as z:
        record = json.loads(z.read(MANIFEST))["skills"][0]
        data = (job_dir / record["rendered_path"]).read_bytes()
        assert z.read(record["artifact_path"]) == data
        assert record["rendered_sha256"] == sha256(data).hexdigest()
        assert record["version"] == record["database_id"] == "unknown"
        assert json.loads(z.read(VERIFICATION))["status"] == "verified"
        assert record["rendered_path"] not in z.namelist()
        if driver is OmpAgent:
            assert b"mcp__openscientist_tools_execute_code" in data
    staged_manifest = f".{MANIFEST}.example.tmp"
    (job_dir / staged_manifest).write_bytes((job_dir / MANIFEST).read_bytes())
    for name in (
        MANIFEST,
        staged_manifest,
        VERIFICATION,
        record["rendered_path"],
        record["artifact_path"],
    ):
        assert artifact_file(job_dir, name, public_reader=True) is None
        assert artifact_file(job_dir, name, public_reader=False) is None
    create_artifacts_zip_file(job_dir, archive, job_dir.name, {ANCHOR: digest}, public_reader=True)
    with ZipFile(archive) as z:
        assert MANIFEST not in z.namelist()
        assert staged_manifest not in z.namelist()
        assert VERIFICATION not in z.namelist()
        assert not any("fixture--label" in path for path in z.namelist())
        assert b"fixture--label" not in z.read("ro-crate-metadata.json")
    (job_dir / MANIFEST).write_text("{}")
    create_artifacts_zip_file(job_dir, archive, job_dir.name, {ANCHOR: digest})
    with ZipFile(archive) as z:
        assert json.loads(z.read(VERIFICATION))["status"] == "mismatch"
    (job_dir / MANIFEST).unlink()
    create_artifacts_zip_file(job_dir, archive, job_dir.name, {ANCHOR: digest})
    with ZipFile(archive) as z:
        assert json.loads(z.read(VERIFICATION))["status"] == "mismatch"
    create_artifacts_zip_file(job_dir, archive, job_dir.name, {EXPECTED: "true"})
    with ZipFile(archive) as z:
        assert json.loads(z.read(VERIFICATION))["status"] == "missing"


async def test_legacy_job_refreshes_without_claiming_historical_bytes(
    tmp_path, db_session, monkeypatch
):
    job = Job(research_question="Legacy fixture")
    db_session.add(job)
    await db_session.commit()
    job_dir = tmp_path / str(job.id)
    job_dir.mkdir()

    @asynccontextmanager
    async def current_session():
        yield db_session

    monkeypatch.setattr("openscientist.database.session.async_session_local", current_session)
    agent = CodexAgent(AgentConfig(job_dir=job_dir, verify_job_skills=True), StubCodexProvider())
    await agent.prepare_job_workspace()
    assert job.version_info is None
    assert not (job_dir / MANIFEST).exists()
    # Existing jobs historically continued when an enabled skill could not be rendered.
    db_session.add(
        Skill(
            name="Bad path", slug="bad", category="../outside", content="bad", content_hash="x" * 64
        )
    )
    await db_session.commit()
    await agent.prepare_job_workspace()
    assert not (job_dir / MANIFEST).exists()
    job.version_info = {EXPECTED: "true"}
    await db_session.commit()
    with pytest.raises(ValueError, match="Unsafe skill filename"):
        await agent.prepare_job_workspace()


def test_partial_preparation_never_publishes_an_oversized_snapshot(tmp_path, monkeypatch):
    agent = CodexAgent(AgentConfig(job_dir=tmp_path), StubCodexProvider())
    skills = [
        Skill(name="Example", category="fixture", slug=slug, content="x" * 800)
        for slug in ("one", "two")
    ]
    monkeypatch.setattr("openscientist.skill_provenance._MAX_BYTES", 1500)
    with pytest.raises(ValueError, match="size cap"):
        materialize(tmp_path, agent.backend.value, skills, agent._write_skill)
    assert not list(tmp_path.iterdir())


def test_archive_refuses_replaced_runtime_file(tmp_path):
    agent = CodexAgent(AgentConfig(job_dir=tmp_path), StubCodexProvider())
    skill = Skill(name="Example", category="fixture", slug="one", content="Synthetic example")
    digest = materialize(tmp_path, agent.backend.value, [skill], agent._write_skill)
    skill_path = tmp_path / ".agents" / "skills" / "fixture--one" / "SKILL.md"
    renamed = tmp_path / ".codex" / "saved"
    renamed.parent.mkdir()
    skill_path.rename(renamed)
    skill_path.symlink_to(renamed)
    archive = tmp_path / "archive.zip"
    create_artifacts_zip_file(tmp_path, archive, tmp_path.name, {ANCHOR: digest})
    with ZipFile(archive) as z:
        assert json.loads(z.read(VERIFICATION))["status"] == "mismatch"
        assert MANIFEST not in z.namelist()
        assert not any(name.startswith("skill-files/") for name in z.namelist())
