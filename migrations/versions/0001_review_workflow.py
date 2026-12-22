"""Persist versioned ticket snapshots, draft work, and agent feedback."""
from alembic import op

revision = "0001_review_workflow"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE tickets (
            id text PRIMARY KEY,
            current_run_id uuid
        )
    """)
    op.execute("""
        CREATE TABLE ticket_snapshots (
            ticket_id text NOT NULL REFERENCES tickets(id),
            revision integer NOT NULL CHECK (revision > 0),
            fingerprint text NOT NULL,
            subject text NOT NULL,
            message text NOT NULL,
            as_of date NOT NULL,
            plan text,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (ticket_id, revision)
        )
    """)
    op.execute("""
        CREATE TABLE draft_runs (
            id uuid PRIMARY KEY,
            ticket_id text NOT NULL,
            snapshot_revision integer NOT NULL,
            pipeline_key text NOT NULL,
            provenance jsonb NOT NULL,
            status text NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued', 'running', 'ready', 'failed')),
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            lease_token uuid,
            lease_until timestamptz,
            decision jsonb,
            telemetry jsonb,
            error_code text,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (ticket_id, snapshot_revision, pipeline_key),
            FOREIGN KEY (ticket_id, snapshot_revision)
                REFERENCES ticket_snapshots(ticket_id, revision),
            CHECK ((status = 'running') = (lease_token IS NOT NULL AND lease_until IS NOT NULL)),
            CHECK ((status = 'ready') = (decision IS NOT NULL))
        )
    """)
    op.execute("""
        ALTER TABLE tickets ADD CONSTRAINT current_run_fk
        FOREIGN KEY (current_run_id) REFERENCES draft_runs(id)
    """)
    op.execute("""
        CREATE INDEX claimable_drafts ON draft_runs (pipeline_key, created_at)
        WHERE status IN ('queued', 'running')
    """)
    op.execute("""
        CREATE TABLE reviews (
            run_id uuid PRIMARY KEY REFERENCES draft_runs(id),
            disposition text NOT NULL
                CHECK (disposition IN ('accepted_unchanged', 'accepted_edited', 'rejected')),
            final_text text,
            note text,
            reviewer text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CHECK ((disposition = 'rejected') = (final_text IS NULL))
        )
    """)
    op.execute("""
        CREATE TABLE knowledge_review_items (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            run_id uuid NOT NULL REFERENCES draft_runs(id),
            kind text NOT NULL CHECK (kind IN ('agent_correction', 'knowledge_gap')),
            status text NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'article_candidate', 'eval_candidate', 'dismissed')),
            created_at timestamptz NOT NULL DEFAULT now(),
            resolved_at timestamptz,
            resolved_by text,
            UNIQUE (run_id, kind),
            CHECK ((status = 'pending') = (resolved_at IS NULL AND resolved_by IS NULL))
        )
    """)


def downgrade():
    op.drop_table("knowledge_review_items")
    op.drop_table("reviews")
    op.drop_constraint("current_run_fk", "tickets", type_="foreignkey")
    op.drop_table("draft_runs")
    op.drop_table("ticket_snapshots")
    op.drop_table("tickets")
