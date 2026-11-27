"""Admin catalog of registered MCP servers and their configuration revisions."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    HttpUrl,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from sqlalchemy import Select, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.mcp_discovery import Inventory
from openscientist.database.models import McpServer
from openscientist.database.models.mcp_server import (
    MCP_SERVER_DISPLAY_NAME_MAX_LENGTH,
    MCP_SERVER_SLUG_PATTERN,
    MCP_SERVER_URL_MAX_LENGTH,
    McpServerCheck,
    McpServerRevision,
)

logger = logging.getLogger(__name__)

_SLUG = re.compile(MCP_SERVER_SLUG_PATTERN)
_HTTP_URL: TypeAdapter[HttpUrl] = TypeAdapter(HttpUrl)
_INVALID_URL = "URL is not a valid HTTP(S) URL"


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _has_blank_or_control(value: str) -> bool:
    return any(char.isspace() or not char.isprintable() for char in value)


class McpServerRegistration(BaseModel):
    """A validated registration. The URL is stored as the HTTP(S) parser
    normalised it, so later readers see one unambiguous form."""

    model_config = ConfigDict(frozen=True)

    slug: str
    display_name: str
    url: str

    @field_validator("slug", mode="before")
    @classmethod
    def _check_slug(cls, value: Any) -> str:
        slug = _text(value).strip()
        if not slug:
            raise ValueError("Slug is required")
        if not _SLUG.fullmatch(slug):
            raise ValueError(
                "Slug must be 1 to 64 lowercase letters, digits or hyphens, "
                "starting and ending with a letter or digit"
            )
        return slug

    @field_validator("display_name", mode="before")
    @classmethod
    def _check_display_name(cls, value: Any) -> str:
        name = _text(value).strip()
        if not name:
            raise ValueError("Display name is required")
        if len(name) > MCP_SERVER_DISPLAY_NAME_MAX_LENGTH:
            raise ValueError(
                f"Display name must be at most {MCP_SERVER_DISPLAY_NAME_MAX_LENGTH} characters"
            )
        if any(not char.isprintable() for char in name):
            raise ValueError("Display name must not contain line breaks or control characters")
        return name

    @field_validator("url", mode="before")
    @classmethod
    def _check_url(cls, value: Any) -> str:
        raw = _text(value)
        if not raw:
            raise ValueError("URL is required")
        if _has_blank_or_control(raw):
            raise ValueError("URL must not contain spaces, line breaks or control characters")
        if len(raw) > MCP_SERVER_URL_MAX_LENGTH:
            raise ValueError(f"URL must be at most {MCP_SERVER_URL_MAX_LENGTH} characters")
        try:
            parts = urlsplit(raw)
        except ValueError:
            raise ValueError(_INVALID_URL) from None
        if parts.scheme.lower() not in ("http", "https"):
            raise ValueError("URL must start with http:// or https://")
        # urlsplit sees no host in "http:///path", which the HTTP(S) parser
        # below would read as host "path".
        if not parts.netloc or not parts.hostname:
            raise ValueError("URL must name a host")
        if "@" in parts.netloc:
            raise ValueError("URL must not contain a user name or password")
        try:
            parsed = _HTTP_URL.validate_python(raw)
        except ValidationError:
            raise ValueError(_INVALID_URL) from None
        if not parsed.host:
            raise ValueError("URL must name a host")
        if parsed.username or parsed.password:
            raise ValueError("URL must not contain a user name or password")
        normalized = str(parsed)
        if len(normalized) > MCP_SERVER_URL_MAX_LENGTH:
            raise ValueError(f"URL must be at most {MCP_SERVER_URL_MAX_LENGTH} characters")
        return normalized


def parse_registration(slug: Any, display_name: Any, url: Any) -> McpServerRegistration | list[str]:
    """The validated registration, or one message for each field that is wrong."""
    try:
        return McpServerRegistration(slug=slug, display_name=display_name, url=url)
    except ValidationError as error:
        messages = []
        for detail in error.errors():
            cause = detail.get("ctx", {}).get("error")
            messages.append(str(cause) if cause is not None else detail["msg"])
        return messages


@dataclass(frozen=True)
class CatalogEntry:
    id: UUID
    slug: str
    display_name: str
    url: str
    revision: int
    disabled: bool
    is_active: bool
    created_by: UUID | None
    created_at: datetime


def _catalog_query() -> Select[Any]:
    latest = (
        select(McpServerRevision)
        .distinct(McpServerRevision.server_id)
        .order_by(McpServerRevision.server_id, McpServerRevision.revision.desc())
        .subquery()
    )
    return select(
        McpServer.id,
        McpServer.slug,
        func.coalesce(latest.c.display_name, McpServer.display_name).label("display_name"),
        func.coalesce(latest.c.url, McpServer.url).label("url"),
        func.coalesce(latest.c.revision, 1).label("revision"),
        func.coalesce(latest.c.disabled, False).label("disabled"),
        McpServer.is_active,
        McpServer.created_by,
        McpServer.created_at,
    ).outerjoin(latest, latest.c.server_id == McpServer.id)


async def list_mcp_servers(session: AsyncSession) -> list[CatalogEntry]:
    result = await session.execute(_catalog_query().order_by(McpServer.slug))
    return [CatalogEntry(**row) for row in result.mappings()]


async def revise_mcp_server(
    session: AsyncSession,
    server_id: UUID,
    expected_revision: int,
    changed_by: UUID,
    *,
    registration: McpServerRegistration | None = None,
) -> tuple[bool, str]:
    """Append an edit, or disable the selected revision when no edit is supplied."""
    current = await current_catalog_entry(session, server_id)
    if current is None:
        return False, "Server no longer exists"
    stale = "The server changed. Reload its current revision before trying again."
    if current.revision != expected_revision:
        return False, stale
    if current.disabled:
        return False, "This server is disabled"
    name, url = current.display_name, current.url
    if registration is not None:
        if registration.slug != current.slug:
            return False, "The server slug cannot change"
        name, url = registration.display_name, registration.url
        if (name, url) == (current.display_name, current.url):
            return True, "No changes to save"
    version = expected_revision + 1
    result = await session.scalar(
        insert(McpServerRevision)
        .values(
            server_id=server_id,
            revision=version,
            display_name=name,
            url=url,
            changed_by=changed_by,
            disabled=registration is None,
        )
        .on_conflict_do_nothing(index_elements=["server_id", "revision"])
        .returning(McpServerRevision.revision)
    )
    if result is None:
        await session.rollback()
        return False, stale
    await session.commit()
    action = "Disabled" if registration is None else "Saved"
    return True, f"{action} {current.slug} at revision {version}"


async def register_mcp_server(
    session: AsyncSession, registration: McpServerRegistration, created_by: UUID
) -> tuple[bool, str]:
    """Add ``registration`` to the catalog as inactive, recorded as registered
    by ``created_by``. A taken slug, even one registered concurrently, adds
    nothing.

    Returns:
        Tuple of (success, message)
    """
    try:
        inserted = await session.scalar(
            insert(McpServer)
            .values(
                slug=registration.slug,
                display_name=registration.display_name,
                url=registration.url,
                created_by=created_by,
            )
            .on_conflict_do_nothing(constraint="uq_mcp_servers_slug")
            .returning(McpServer.id)
        )
    except IntegrityError:
        await session.rollback()
        logger.warning("The database refused the MCP server %r", registration.slug, exc_info=True)
        return False, "The MCP server could not be registered"
    if inserted is None:
        await session.rollback()
        return False, f'An MCP server with the slug "{registration.slug}" is already registered'
    await session.commit()
    return True, f'Registered "{registration.display_name}" as inactive'


async def current_catalog_entry(session: AsyncSession, server_id: UUID) -> CatalogEntry | None:
    row = (
        (await session.execute(_catalog_query().where(McpServer.id == server_id)))
        .mappings()
        .one_or_none()
    )
    return CatalogEntry(**row) if row is not None else None


async def record_discovery(
    session: AsyncSession, entry: CatalogEntry, started_at: datetime, result: Inventory
) -> None:
    write = insert(McpServerCheck).values(
        server_id=entry.id,
        revision=entry.revision,
        started_at=started_at,
        status=result.status,
        identity=result.identity,
        tools=list(result.tools),
    )
    # A slower probe of an older revision (or an earlier click) must not replace a newer check.
    await session.execute(
        write.on_conflict_do_update(
            index_elements=[McpServerCheck.server_id],
            set_={
                key: write.excluded[key]
                for key in ("revision", "started_at", "status", "identity", "tools")
            },
            where=(McpServerCheck.revision < entry.revision)
            | (
                (McpServerCheck.revision == entry.revision)
                & (McpServerCheck.started_at < started_at)
            ),
        )
    )
    await session.commit()
