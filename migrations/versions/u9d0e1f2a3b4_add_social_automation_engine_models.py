"""Compatibility marker for installations that recorded the legacy u9 revision.

Revision ID: u9d0e1f2a3b4
Revises: y9d0e1f2a3b4

The social automation schema is created by the restored y9 revision. This
follow-on marker preserves databases that already recorded u9 while allowing
databases recorded at y9 to advance without replaying schema changes.
"""

from alembic import op

revision = "u9d0e1f2a3b4"
down_revision = "y9d0e1f2a3b4"
branch_labels = None
depends_on = None


def upgrade():
    # Intentionally empty: schema changes are owned by the y9 compatibility
    # revision. Existing installations already at u9 will not rerun this.
    pass


def downgrade():
    # Keep the schema intact during compatibility-history rollback.
    pass
