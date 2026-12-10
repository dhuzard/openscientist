"""Behavioral guards for the human-in-the-loop Skill Creator page."""

import pytest
from nicegui import ui
from nicegui.client import Client

from openscientist.skill_authoring import SkillValidationFinding
from openscientist.webapp_components.pages.skill_create import _brief_ready, _can_export
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage
from tests.webapp.test_skill_detail_page import skill_reader  # noqa: F401


def test_brief_requires_human_purpose_and_triggers() -> None:
    assert not _brief_ready({"purpose": "Analyze assays", "triggers": ""})
    assert not _brief_ready({"purpose": "", "triggers": "Use for assay tables"})
    assert _brief_ready(
        {
            "purpose": "Analyze assays",
            "triggers": "Use for assay tables; not for images",
        }
    )


def test_export_requires_acceptance_and_no_errors() -> None:
    brief = {"purpose": "Analyze assays", "triggers": "Use for assay tables"}
    warning = (SkillValidationFinding("warning", "review", "Review this."),)
    error = (SkillValidationFinding("error", "invalid", "Fix this."),)

    assert not _can_export(brief, warning, accepted=False)
    assert not _can_export(brief, error, accepted=True)
    assert _can_export(brief, warning, accepted=True)


@pytest.mark.asyncio
async def test_creator_renders_the_draft_and_export_actions(
    database: Forwarder,
    skill_reader: dict[str, str],  # noqa: F811
    served_page: ServedPage,
) -> None:
    from openscientist.webapp_components.pages.skill_create import skill_create_page

    def labels(client: Client) -> set[str]:
        return {e.text for e in client.elements.values() if isinstance(e, ui.button)}

    _, buttons = await served_page(skill_reader["token"], skill_create_page, labels)
    assert {"Generate with AI", "Run checks", "Accept this draft", "Download SKILL.md"} <= buttons
