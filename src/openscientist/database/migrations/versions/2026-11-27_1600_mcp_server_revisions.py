"""Keep the configuration of each MCP server revision."""

from alembic import op

revision = "mcp_server_revisions"
down_revision = "mcp_servers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        r"""
        CREATE TABLE mcp_server_revisions (
            server_id uuid NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,
            revision integer NOT NULL CONSTRAINT ck_mcp_server_revision_number CHECK (revision >= 2),
            display_name text NOT NULL CONSTRAINT ck_mcp_server_revision_name CHECK (
                display_name = btrim(display_name) AND char_length(display_name) BETWEEN 1 AND 200
            ),
            url text NOT NULL CONSTRAINT ck_mcp_server_revision_url CHECK (
                url ~ '^https?://[^\s/?#@]+([/?#][^\s]*)?$' AND char_length(url) <= 2048
            ),
            disabled boolean NOT NULL,
            changed_by uuid REFERENCES users(id) ON DELETE SET NULL,
            changed_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (server_id, revision)
        )
        """
    )
    op.execute("ALTER TABLE mcp_server_revisions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE mcp_server_revisions FORCE ROW LEVEL SECURITY")
    op.execute(
        "REVOKE ALL ON mcp_server_revisions FROM openscientist_app, openscientist_agent, "
        "openscientist_web, openscientist_admin, PUBLIC"
    )
    op.execute("GRANT SELECT, INSERT ON mcp_server_revisions TO openscientist_admin")


def downgrade() -> None:
    op.execute("DROP TABLE mcp_server_revisions")
