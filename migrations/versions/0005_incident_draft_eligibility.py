"""Keep broad semantic matches visible without automatically replacing their drafts."""
from alembic import op
import sqlalchemy as sa

revision = "0005_incident_draft_eligibility"
down_revision = "0004_incident_exclusions"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("incident_reports", sa.Column(
        "draft_eligible", sa.Boolean(), nullable=False, server_default=sa.true(),
    ))


def downgrade():
    op.drop_column("incident_reports", "draft_eligible")
