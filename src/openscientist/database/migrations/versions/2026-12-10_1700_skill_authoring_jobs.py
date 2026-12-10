"""Recognize tool-free Skill Creator jobs in the normal job queue."""

from alembic import op

revision = "skill_authoring_jobs"
down_revision = "osai_mcp_admin_heads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint(
        "ck_jobs_kind", "jobs", "kind IN ('discovery', 'plan', 'skill_draft')"
    )


def downgrade() -> None:
    # Preserve the job and its attributed costs. A queued draft must not be
    # picked up as a discovery after the older application is installed.
    op.execute("ALTER TABLE jobs NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        UPDATE jobs SET status = 'cancelled', ended_at = now(),
            cancellation_reason = 'Skill Creator was removed from this deployment'
        WHERE kind = 'skill_draft' AND status NOT IN ('completed', 'failed', 'cancelled')
    """)
    op.execute("UPDATE jobs SET kind = 'discovery', is_public = false WHERE kind = 'skill_draft'")
    op.execute("ALTER TABLE jobs FORCE ROW LEVEL SECURITY")
    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", "kind IN ('discovery', 'plan')")
