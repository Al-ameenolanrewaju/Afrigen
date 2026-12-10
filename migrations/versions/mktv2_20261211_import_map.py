"""Add idempotent legacy import ledger for marketing v2.

Revision ID: mktv2_20261211_import_map
Revises: mktv2_20261210
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "mktv2_20261211_import_map"
down_revision = "mktv2_20261210"
branch_labels = None
depends_on = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("v2_legacy_import_map"):
        op.create_table(
            "v2_legacy_import_map",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("source_table", sa.String(80), nullable=False),
            sa.Column("source_id", sa.String(120), nullable=False),
            sa.Column("target_table", sa.String(80), nullable=True),
            sa.Column("target_id", sa.String(120), nullable=True),
            sa.Column("import_status", sa.String(24), nullable=False),
            sa.Column("source_fingerprint", sa.String(64), nullable=False),
            sa.Column("source_snapshot", JSON_TYPE, nullable=False),
            sa.Column("review_reason", sa.Text(), nullable=True),
            sa.Column("imported_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("tenant_id", "source_table", "source_id", name="uq_v2_legacy_import_source"),
            sa.CheckConstraint(
                "import_status IN ('imported','review_required','snapshot_only')",
                name="ck_v2_legacy_import_status",
            ),
        )
        op.create_index(
            "ix_v2_legacy_import_tenant_status",
            "v2_legacy_import_map",
            ["tenant_id", "import_status"],
        )
    if bind.dialect.name == "postgresql":
        op.execute('ALTER TABLE public."v2_legacy_import_map" ENABLE ROW LEVEL SECURITY')
        op.execute('REVOKE ALL ON TABLE public."v2_legacy_import_map" FROM PUBLIC')
        op.execute("""
            DO $body$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                    EXECUTE 'REVOKE ALL ON TABLE public."v2_legacy_import_map" FROM anon';
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                    EXECUTE 'REVOKE ALL ON TABLE public."v2_legacy_import_map" FROM authenticated';
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                    EXECUTE 'CREATE POLICY "v2_legacy_import_map_service_role_all" ON public."v2_legacy_import_map" FOR ALL TO service_role USING (true) WITH CHECK (true)';
                END IF;
            END
            $body$;
        """)


def downgrade():
    op.drop_table("v2_legacy_import_map")
