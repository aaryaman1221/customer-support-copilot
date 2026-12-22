"""Add scoped incident detection, versioned updates, and review provenance."""
from alembic import op

revision = "0003_incident_triage"
down_revision = "0002_zendesk_intake"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE support_incidents (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            scope text NOT NULL,
            signal text NOT NULL,
            title text NOT NULL,
            status text NOT NULL DEFAULT 'candidate'
                CHECK (status IN ('candidate', 'open', 'resolved', 'dismissed')),
            first_seen_at timestamptz NOT NULL,
            detected_at timestamptz NOT NULL,
            revision integer NOT NULL DEFAULT 0 CHECK (revision >= 0)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX support_incidents_active_signal
            ON support_incidents (scope, signal) WHERE status IN ('candidate', 'open')
    """)
    op.execute("""
        CREATE TABLE incident_reports (
            ticket_id text PRIMARY KEY REFERENCES tickets(id),
            scope text NOT NULL,
            signal text NOT NULL,
            reporter text NOT NULL,
            observed_at timestamptz NOT NULL,
            incident_id bigint REFERENCES support_incidents(id)
        )
    """)
    op.execute("""
        CREATE INDEX incident_reports_unmatched
            ON incident_reports (scope, signal, observed_at)
            WHERE incident_id IS NULL
    """)
    op.execute("CREATE INDEX incident_reports_members ON incident_reports (incident_id, observed_at)")
    op.execute("""
        CREATE TABLE incident_updates (
            incident_id bigint NOT NULL REFERENCES support_incidents(id),
            revision integer NOT NULL CHECK (revision > 0),
            phase text NOT NULL CHECK (phase IN ('investigating', 'identified', 'monitoring', 'resolved')),
            body text NOT NULL CHECK (length(trim(body)) > 0),
            reviewer text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (incident_id, revision)
        )
    """)
    op.execute("""
        ALTER TABLE reviews ADD COLUMN incident_id bigint, ADD COLUMN incident_revision integer,
        ADD CONSTRAINT reviews_incident_update_fk FOREIGN KEY (incident_id, incident_revision)
            REFERENCES incident_updates(incident_id, revision) MATCH FULL
    """)


def downgrade():
    op.drop_constraint("reviews_incident_update_fk", "reviews", type_="foreignkey")
    op.drop_column("reviews", "incident_revision")
    op.drop_column("reviews", "incident_id")
    op.drop_table("incident_updates")
    op.drop_table("incident_reports")
    op.drop_table("support_incidents")
