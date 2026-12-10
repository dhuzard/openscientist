"""Preserve unfinished discovery iterations and queued early reports."""

import sqlalchemy as sa
from alembic import op

revision = "active_job_controls"
down_revision = "skill_authoring_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("discovery_resume_iteration", sa.Integer(), nullable=True))
    op.add_column(
        "jobs",
        sa.Column(
            "early_report_requested", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )

    # Older forks recorded this checkpoint in jobs.resume_iteration, which
    # upstream's drop_draft_schema removed. A resume could already have
    # queued the job. A fresh waiting job has never passed iteration one.
    op.execute("ALTER TABLE jobs NO FORCE ROW LEVEL SECURITY")
    op.execute(
        """UPDATE jobs SET discovery_resume_iteration = greatest(1, current_iteration)
           WHERE kind = 'discovery' AND (status = 'paused' OR
              (status IN ('pending', 'queued') AND current_iteration > 1))"""
    )
    op.execute("ALTER TABLE jobs FORCE ROW LEVEL SECURITY")

    # The agent may finish a job, but may never choose a restart checkpoint.
    op.execute(
        """CREATE FUNCTION clear_finished_discovery_resume_iteration() RETURNS trigger
           LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
           BEGIN NEW.discovery_resume_iteration := NULL; RETURN NEW; END $$"""
    )
    op.execute(
        """CREATE TRIGGER jobs_clear_finished_discovery_resume_iteration BEFORE UPDATE OF status ON jobs
           FOR EACH ROW WHEN (NEW.discovery_resume_iteration IS NOT NULL AND
               NEW.status IN ('completed','failed','cancelled'))
           EXECUTE FUNCTION clear_finished_discovery_resume_iteration()"""
    )


def downgrade() -> None:
    # Old workers would start queued early reports and resumes as new discoveries.
    op.execute("ALTER TABLE jobs NO FORCE ROW LEVEL SECURITY")
    op.execute(
        """UPDATE jobs SET status = 'cancelled', ended_at = now(),
           cancellation_reason = 'Active-job controls were removed'
           WHERE status = 'paused' OR (
               status IN ('pending', 'queued', 'running', 'awaiting_feedback', 'generating_report')
               AND (discovery_resume_iteration IS NOT NULL OR early_report_requested)
           )"""
    )
    op.execute("ALTER TABLE jobs FORCE ROW LEVEL SECURITY")
    op.execute("DROP TRIGGER jobs_clear_finished_discovery_resume_iteration ON jobs")
    op.execute("DROP FUNCTION clear_finished_discovery_resume_iteration()")
    op.drop_column("jobs", "early_report_requested")
    op.drop_column("jobs", "discovery_resume_iteration")
