"""Keep manual unlink decisions out of future incident matching."""
from alembic import op

revision = "0004_incident_exclusions"
down_revision = "0003_incident_triage"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE incident_reports ADD COLUMN excluded_at timestamptz")


def downgrade():
    op.drop_column("incident_reports", "excluded_at")
