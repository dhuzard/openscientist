"""Join the OSAI and MCP administration migration branches."""

revision = "osai_mcp_admin_heads"
down_revision = ("research_plans", "mcp_server_checks")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Join the branches without changing either schema."""


def downgrade() -> None:
    """Separate the branches without changing either schema."""
