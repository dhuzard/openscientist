"""One user-requested revision of a Skill Creator draft, as a metered job."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx

from openscientist.job.repository import get_job
from openscientist.job.types import JobKind, JobStatus
from openscientist.job_files import read_job_file_text, write_job_file
from openscientist.job_manager import JobManager
from openscientist.providers import get_provider
from openscientist.providers.base import LLM_PROXY_URL_ENV, ClaudeCompatible, CodexCompatible
from openscientist.skill_authoring import (
    _MAX_AUTHORING_RESPONSE_CHARS,
    _SYSTEM_PROMPT,
    SkillAuthoringBrief,
    SkillDraftRequest,
    SkillDraftResult,
    build_skill_authoring_prompt,
    parse_skill_authoring_response,
    validate_skill_markdown,
)

_REQUEST_FILE = "request.json"
_RESPONSE_FILE = "inputs/skill-draft-result.json"
_MAX_FILE_BYTES = 2 * 1024 * 1024


async def start_draft(manager: JobManager, owner: UUID, request: SkillDraftRequest) -> str:
    build_skill_authoring_prompt(request)  # Check the combined size before creating the job.
    job = await manager.create_job(
        job_id=str(uuid4()),
        owner_id=str(owner),
        kind=JobKind.SKILL_DRAFT,
        research_question=request.brief.purpose,
        short_title="Skill draft: " + (request.brief.proposed_name or request.brief.purpose),
        max_iterations=1,
        data_files=[],
        input_files={_REQUEST_FILE: json.dumps(asdict(request), ensure_ascii=False).encode()},
    )
    return job.job_id


def _read(job_dir: Path, name: str) -> dict[str, Any]:
    raw = read_job_file_text(job_dir, name, max_size=_MAX_FILE_BYTES)
    if raw is None:
        raise ValueError("The saved skill draft is unavailable.")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("The saved skill draft is invalid.")
    return data


def _request(job_dir: Path) -> SkillDraftRequest:
    data = _read(job_dir, f"inputs/{_REQUEST_FILE}")
    brief = data.get("brief")
    if not isinstance(brief, dict) or not all(isinstance(v, str) for v in brief.values()):
        raise ValueError("The saved skill brief is invalid.")
    if not {"purpose", "triggers"} <= brief.keys() <= {f.name for f in fields(SkillAuthoringBrief)}:
        raise ValueError("The saved skill brief has unexpected fields.")
    draft, feedback = data.get("current_draft"), data.get("feedback")
    if not isinstance(draft, str) or not isinstance(feedback, str):
        raise ValueError("The saved draft or feedback is invalid.")
    return SkillDraftRequest(SkillAuthoringBrief(**brief), draft, feedback)


async def load_draft(
    jobs_dir: Path, job_id: UUID, owner: UUID
) -> tuple[SkillAuthoringBrief, SkillDraftResult]:
    job = await get_job(str(job_id), user_id=owner)
    if not (
        job
        and job.owner_id == owner
        and job.kind == JobKind.SKILL_DRAFT
        and job.status == JobStatus.COMPLETED
    ):
        raise ValueError("This completed skill draft is unavailable.")
    return await asyncio.to_thread(_saved_revision, jobs_dir / str(job_id))


def _saved_revision(job_dir: Path) -> tuple[SkillAuthoringBrief, SkillDraftResult]:
    request = _request(job_dir)
    data = _read(job_dir, _RESPONSE_FILE)
    text = data.get("draft_markdown")
    questions = data.get("questions")
    if not isinstance(questions, list) or not all(isinstance(q, str) for q in questions):
        raise ValueError("The saved skill draft has invalid questions.")
    if not isinstance(text, str) or len(text) > _MAX_AUTHORING_RESPONSE_CHARS:
        raise ValueError("The saved skill draft is invalid.")
    return request.brief, SkillDraftResult(
        str(data.get("assistant_message", "")),
        text,
        tuple(questions[:3]),
        validate_skill_markdown(text),
    )


async def _response_text(lines: AsyncIterator[str]) -> str:
    """Read the completed Responses event (also used by ChatGPT subscription accounts)."""
    parts: list[str] = []
    size = 0
    completed = False
    async for line in lines:
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        event = json.loads(line[6:])
        if event.get("type") == "response.output_item.done":
            item = event["item"]
            if item.get("type") == "message":
                for part in item["content"]:
                    if part.get("type") == "output_text":
                        size += len(part["text"])
                        if size > _MAX_AUTHORING_RESPONSE_CHARS:
                            raise ValueError("The generated skill is too large.")
                        parts.append(part["text"])
        if event.get("type") == "response.completed":
            completed = True
    if completed and parts:
        return "".join(parts)
    raise ValueError("The model did not return a complete skill draft.")


async def _completion(prompt: str, job_dir: Path) -> str:
    provider = get_provider()
    model = provider.effective_model_name()
    if isinstance(provider, ClaudeCompatible):
        from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

        provider.setup_environment()
        options = ClaudeAgentOptions(
            cwd=str(job_dir),
            model=model,
            system_prompt=_SYSTEM_PROMPT,
            tools=[],
            skills=[],
            setting_sources=[],
            mcp_servers={},
            max_turns=1,
            extra_args={"strict-mcp-config": None},
            permission_mode="dontAsk",
            env={**provider.claude_sdk_env(), "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1"},
        )
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, ResultMessage) and not message.is_error and message.result:
                return message.result
        raise ValueError("The model did not return a skill draft.")

    url = os.environ.get(LLM_PROXY_URL_ENV)
    token = os.environ.get("OPENAI_API_KEY") or os.environ.get("AZURE_OPENAI_API_KEY")
    if not url or not token or not model:
        raise ValueError("Skill drafting needs a proxied provider with an explicit model.")
    async with httpx.AsyncClient(
        base_url=url.rstrip("/") + "/",
        headers={"Authorization": f"Bearer {token}"},
        timeout=300,
        trust_env=False,
    ) as client:
        if isinstance(provider, CodexCompatible):
            body = {
                "model": model,
                "instructions": _SYSTEM_PROMPT,
                "store": False,
                "input": [{"role": "user", "content": prompt}],
                "stream": True,
            }
            async with client.stream("POST", "responses", json=body) as response:
                response.raise_for_status()
                return await _response_text(response.aiter_lines())
        response = await client.post(
            "chat/completions",
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
            },
        )
        response.raise_for_status()
        return str(response.json()["choices"][0]["message"]["content"])


async def run_skill_draft(job_dir: Path) -> dict[str, Any]:
    from openscientist.orchestrator.iteration import update_job_status

    status = "completed"
    error = None
    try:
        if not await update_job_status(job_dir, "running", allowed_from=("running",)):
            return {"job_id": job_dir.name, "status": "cancelled"}
        request = _request(job_dir)
        raw = await _completion(build_skill_authoring_prompt(request), job_dir)
        result = parse_skill_authoring_response(raw, fallback_draft=request.current_draft)
        write_job_file(job_dir, _RESPONSE_FILE, json.dumps(result, ensure_ascii=False))
    except Exception as exc:
        # Provider exceptions may include request bodies or authentication details.
        error = f"Skill drafting failed ({type(exc).__name__}). Your original draft is preserved."
        status = "failed"
    if not await update_job_status(job_dir, status, error_message=error, allowed_from=("running",)):
        status = "cancelled"
    return {"job_id": job_dir.name, "status": status, "iterations": 1, "findings": 0}
