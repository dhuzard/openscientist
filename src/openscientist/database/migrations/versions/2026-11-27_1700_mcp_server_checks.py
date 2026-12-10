"""Store the latest admin connectivity check for each registered MCP server."""

from alembic import op

revision = "mcp_server_checks"
down_revision = "mcp_server_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE mcp_server_checks (
            server_id uuid PRIMARY KEY REFERENCES mcp_servers(id) ON DELETE CASCADE,
            revision integer NOT NULL,
            started_at timestamptz NOT NULL,
            status text NOT NULL,
            identity text NOT NULL,
            tools text[] NOT NULL
        )
    """)
    op.execute("ALTER TABLE mcp_server_checks ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE mcp_server_checks FORCE ROW LEVEL SECURITY")
    op.execute(
        "REVOKE ALL ON mcp_server_checks FROM openscientist_app, openscientist_agent, "
        "openscientist_web, openscientist_admin, PUBLIC"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON mcp_server_checks TO openscientist_admin")


def downgrade() -> None:
    op.execute("DROP TABLE mcp_server_checks")
