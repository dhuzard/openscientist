"""
Mako script used for generating migration files.

This is the default template that Alembic uses when creating new migration files.
"""

"""Join research plans and MCP administration migrations

Revision ID: osai_mcp_admin_heads
Revises: research_plans, mcp_server_checks
Create Date: 2026-12-10 13:19:22.547046+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'osai_mcp_admin_heads'
down_revision: Union[str, None] = ('research_plans', 'mcp_server_checks')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade database schema."""
    pass


def downgrade() -> None:
    """Downgrade database schema."""
    pass
