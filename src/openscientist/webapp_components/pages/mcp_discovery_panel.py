"""Admin action for checking a single catalog revision."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from nicegui import ui

from openscientist.admin.mcp_discovery import discover_tools
from openscientist.admin.mcp_servers import CatalogEntry, current_catalog_entry, record_discovery
from openscientist.database.models.mcp_server import McpServerCheck
from openscientist.webapp_components.utils import in_page_client
from openscientist.webapp_components.utils.permissions import admin_access

logger = logging.getLogger(__name__)


def _show_result(entry: CatalogEntry, check: McpServerCheck | None) -> None:
    if check is None:
        ui.label("No connection test recorded.")
        return
    checked = check.started_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    ui.label(f"{check.status} · Admin web service · {checked} · Revision {check.revision}")
    if check.revision != entry.revision or entry.disabled:
        ui.label(
            "Stale result for an earlier configuration."
            if check.revision != entry.revision
            else "Server disabled."
        )
        return
    if check.status == "Connected":
        ui.label(f"{check.identity} · {len(check.tools)} tools")
        for name in check.tools:
            ui.label(f"{entry.slug}/{name}")


async def render_discovery(entry: CatalogEntry, clear_catalog: Callable[[], object]) -> None:
    access = await admin_access()
    if access is None:
        clear_catalog()
        return
    async with access.session() as session:
        check = await session.get(McpServerCheck, entry.id)
        current = await current_catalog_entry(session, entry.id)
    if current is None:
        return
    result_area = ui.column()
    with result_area:
        _show_result(current, check)
    if current.disabled or current.revision != entry.revision:
        return
    button = ui.button("Test connection", icon="sync")

    @in_page_client
    async def run() -> None:
        if not button.enabled:
            return
        button.disable()
        try:
            access = await admin_access()
            if access is None:
                clear_catalog()
                return
            async with access.session() as session:
                selected = await current_catalog_entry(session, entry.id)
            if selected is None or selected.disabled or selected.revision != entry.revision:
                ui.notify("The server changed. Select its current revision.", type="warning")
                return
            started = datetime.now(UTC)
            inventory = await discover_tools(selected.url)
            access = await admin_access()
            if access is None:
                clear_catalog()
                return
            async with access.session() as session:
                await record_discovery(session, selected, started, inventory)
                current = await current_catalog_entry(session, entry.id)
                check = await session.get(McpServerCheck, entry.id)
            if current is not None and not result_area.is_deleted:
                result_area.clear()
                with result_area:
                    _show_result(current, check)
        except Exception:
            logger.exception("Failed to check MCP registration %s", entry.slug)
            ui.notify("Connection test could not be recorded.", type="negative")
        finally:
            if not button.is_deleted:
                button.enable()

    button.on_click(run)
