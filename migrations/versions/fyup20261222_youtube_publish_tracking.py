"""Track direct YouTube publishing for Faceless Studio renders."""
from alembic import op
import sqlalchemy as sa

revision = "fyup20261222"
down_revision = "fnd20261222"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("faceless_youtube_render_jobs")}
    if "youtube_video_id" not in columns:
        op.add_column("faceless_youtube_render_jobs", sa.Column("youtube_video_id", sa.String(length=80), nullable=True))
    if "youtube_video_url" not in columns:
        op.add_column("faceless_youtube_render_jobs", sa.Column("youtube_video_url", sa.String(length=500), nullable=True))


def downgrade():
    # Preserve publishing history during rollback.
    pass
