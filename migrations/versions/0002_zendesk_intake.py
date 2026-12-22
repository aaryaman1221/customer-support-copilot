"""Record each Zendesk delivery and its durable ticket-fetch job."""
from alembic import op

revision = "0002_zendesk_intake"
down_revision = "0001_review_workflow"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE zendesk_deliveries (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            account_id text NOT NULL,
            webhook_id text NOT NULL,
            invocation_id text NOT NULL,
            external_ticket_id bigint NOT NULL CHECK (external_ticket_id > 0),
            status text NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued', 'running', 'done', 'failed')),
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            available_at timestamptz NOT NULL DEFAULT now(),
            lease_token uuid,
            lease_until timestamptz,
            run_id uuid REFERENCES draft_runs(id),
            error_code text,
            received_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (account_id, webhook_id, invocation_id),
            CHECK ((status = 'running') = (lease_token IS NOT NULL AND lease_until IS NOT NULL)),
            CHECK ((status = 'done') = (run_id IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE INDEX zendesk_pending_ticket ON zendesk_deliveries (account_id, external_ticket_id, id)
        WHERE status IN ('queued', 'running')
    """)


def downgrade():
    op.drop_table("zendesk_deliveries")
