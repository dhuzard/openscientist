"""Per-job record of the enabled skills actually presented to an agent."""

import hashlib
import json
import platform
import re
import stat
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from openscientist.database.models import Skill
from openscientist.job_files import open_job_file, write_job_file

MANIFEST = "skill-manifest.json"
VERIFICATION = "skill-verification.json"
ARCHIVE_FILES = "skill-files"
ANCHOR = "skill_manifest_sha256"
EXPECTED = "skill_manifest_expected"
# Bound both single reads from the job workspace and the combined verified snapshot.
_MAX_BYTES = 50 * 1024 * 1024
UNKNOWN = "unknown"
STAGING_PREFIX = ".openscientist-skill-stage-"
ROOTS = {"codex": ".agents/skills", "omp": ".omp/skills", "claude_code": ".claude/skills"}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _component(value: str) -> str:
    if not value or value in (".", "..") or re.search(r"[\\/:\x00-\x1f]", value):
        raise ValueError("Unsafe skill filename component")
    return value


def _regular_file(job_dir: Path, relative: str) -> Path:
    path = job_dir / relative
    if any(p.is_symlink() for p in (path, *path.parents) if p.is_relative_to(job_dir)):
        raise ValueError(f"Linked skill path: {relative}")
    return path


def _rendered_path(backend: str, name: str) -> str:
    leaf = f"{name}.md" if backend == "claude_code" else f"{name}/SKILL.md"
    return f"{ROOTS[backend]}/{leaf}"


def _installed_paths(job_dir: Path, backend: str) -> set[str]:
    root = _regular_file(job_dir, ROOTS[backend])
    paths = set()
    for file in root.rglob("*"):
        if file.is_symlink():
            raise ValueError("Linked item in materialized skills")
        mode = file.lstat().st_mode
        if stat.S_ISREG(mode):
            paths.add(file.relative_to(job_dir).as_posix())
        elif not stat.S_ISDIR(mode):
            raise ValueError("Non-regular item in materialized skills")
    return paths


def _read(job_dir: Path, relative: str) -> bytes:
    with open_job_file(job_dir, relative, max_size=_MAX_BYTES) as file:
        return file.read_all()


def _stage_skills(
    stage: Path, backend: str, skills: list[Skill], write: Callable[[Path, Skill], None]
) -> dict[str, Skill]:
    targets: dict[str, Skill] = {}
    for skill in skills:
        name = f"{_component(skill.category)}--{_component(skill.slug)}"
        relative = _rendered_path(backend, name)
        if relative in targets:
            raise ValueError(f"Duplicate rendered skill: {name}")
        write(stage / ROOTS[backend], skill)
        targets[relative] = skill
    return targets


def refresh_legacy_skills(
    job_dir: Path, backend: str, skills: list[Skill], write: Callable[[Path, Skill], None]
) -> None:
    """Historical jobs refreshed enabled files on each run and have no discovery snapshot."""
    with TemporaryDirectory(dir=job_dir, prefix=STAGING_PREFIX) as temp:
        stage = Path(temp)
        for relative in _stage_skills(stage, backend, skills, write):
            target = _regular_file(job_dir, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            write_job_file(job_dir, relative, _read(stage, relative))


def materialize(
    job_dir: Path,
    backend: str,
    skills: list[Skill],
    write: Callable[[Path, Skill], None],
    chosen: frozenset[str] | None = None,
) -> str:
    """Stage all renderings, then publish. Retrying a partial write requires matching bytes."""
    records = []
    with TemporaryDirectory(dir=job_dir, prefix=STAGING_PREFIX) as temp:
        stage = Path(temp)
        wanted = _stage_skills(stage, backend, skills, write)
        size = 0
        for relative, skill in sorted(wanted.items()):
            rendered = _read(stage, relative)
            size += len(rendered)
            if size > _MAX_BYTES:
                raise ValueError("Skill snapshot exceeds the size cap")
            name = f"{skill.category}--{skill.slug}"
            records.append(
                {
                    "category": skill.category,
                    "slug": skill.slug,
                    "database_id": str(skill.id) if skill.id else UNKNOWN,
                    "version": skill.version if skill.version is not None else UNKNOWN,
                    "source_id": str(skill.source_id) if skill.source_id else UNKNOWN,
                    "source_path": skill.source_path or UNKNOWN,
                    "source_revision": skill.commit_sha or UNKNOWN,
                    "ingestion_sha256": skill.content_hash or UNKNOWN,
                    "rendered_path": relative,
                    "artifact_path": f"{ARCHIVE_FILES}/{name}.md",
                    "rendered_sha256": sha256(rendered),
                }
            )
        if _installed_paths(job_dir, backend) - wanted.keys():
            raise ValueError("Existing job skill set differs from the registry snapshot")
        manifest = {
            "schema_version": 1,
            "job_id": job_dir.name,
            "backend": backend,
            "runtime": {"python": platform.python_version(), "PyYAML": metadata.version("PyYAML")},
            "selection": "all_enabled" if chosen is None else "plan_selection_plus_workflow",
            "requested_keys": sorted(chosen) if chosen is not None else None,
            "skills": records,
        }
        manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
        if size + len(manifest_bytes) > _MAX_BYTES:
            raise ValueError("Skill snapshot exceeds the size cap")
        (stage / MANIFEST).write_bytes(manifest_bytes)
        for relative in [*sorted(wanted), MANIFEST]:
            target = _regular_file(job_dir, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            staged = _read(stage, relative)
            if target.exists():
                if _read(job_dir, relative) != staged:
                    raise ValueError(f"Existing job skill bytes differ: {relative}")
            else:
                write_job_file(job_dir, relative, staged)
    return sha256(manifest_bytes)


def read_snapshot(
    job_dir: Path, job_id: str, digest: str, backend: str | None = None
) -> tuple[bytes, dict[str, bytes]]:
    """Read only canonical runtime paths from the database-bound manifest."""
    raw = _read(job_dir, MANIFEST)
    if sha256(raw) != digest:
        raise ValueError("Manifest hash differs from the job record")
    manifest = json.loads(raw)
    recorded = manifest["backend"]
    if (
        manifest["schema_version"] != 1
        or manifest["job_id"] != job_id
        or recorded not in ROOTS
        or (backend is not None and backend != recorded)
    ):
        raise ValueError("Manifest identity or backend mismatch")
    files: dict[str, bytes] = {}
    paths = set()
    size = len(raw)
    for skill in manifest["skills"]:
        name = f"{_component(skill['category'])}--{_component(skill['slug'])}"
        relative = _rendered_path(recorded, name)
        archive_name = f"{ARCHIVE_FILES}/{name}.md"
        if (
            skill["rendered_path"] != relative
            or skill["artifact_path"] != archive_name
            or relative in paths
        ):
            raise ValueError("Invalid skill path in manifest")
        data = _read(job_dir, relative)
        size += len(data)
        if size > _MAX_BYTES:
            raise ValueError("Skill snapshot exceeds the size cap")
        if sha256(data) != skill["rendered_sha256"]:
            raise ValueError(f"Rendered skill hash mismatch: {relative}")
        files[archive_name] = data
        paths.add(relative)
    if _installed_paths(job_dir, recorded) != paths:
        raise ValueError("Materialized skill set differs from the manifest")
    return raw, files


def archive_snapshot(zip_file: ZipFile, job_dir: Path, job_id: str, digest: str | None) -> int:
    result = {"job_id": job_id, "manifest_sha256": digest or UNKNOWN, "status": "missing"}
    count = 0
    if digest:
        try:
            raw, files = read_snapshot(job_dir, job_id, digest)
        except (OSError, ValueError, KeyError, TypeError):
            result.update(
                status="mismatch",
                reason="The recorded manifest or rendered skills could not be verified",
            )
        else:
            zip_file.writestr(MANIFEST, raw)
            for name, data in files.items():
                zip_file.writestr(name, data)
            result["status"] = "verified"
            count = 1 + len(files)
    elif (job_dir / MANIFEST).exists():
        result.update(status="mismatch", reason="Manifest has no matching database record")
    else:
        result["reason"] = "No skill manifest was recorded for this job"
    zip_file.writestr(VERIFICATION, json.dumps(result, sort_keys=True) + "\n")
    return count + 1
