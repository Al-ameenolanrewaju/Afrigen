"""Add durable push delivery tables and restrict their API exposure.

Revision ID: pnh20261226
Revises: ytlf20261225
"""
from alembic import op
import sqlalchemy as sa

revision = "pnh20261226"
down_revision = "ytlf20261225"
branch_labels = None
depends_on = None


def upgrade():
    # push_subscriptions is bootstrapped by the Flask application today rather
    # than by an earlier Alembic revision. Create it here when migrating a
    # fresh database; preserve the existing table on already-running installs.
    bind = op.get_bind()
    created_push_subscriptions = not sa.inspect(bind).has_table("push_subscriptions")
    if created_push_subscriptions:
        op.create_table(
            "push_subscriptions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("endpoint", sa.Text(), nullable=False, unique=True),
            sa.Column("p256dh", sa.String(length=255), nullable=False),
            sa.Column("auth", sa.String(length=255), nullable=False),
            sa.Column("expiration_time", sa.BigInteger(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_push_subscriptions_user_id", "push_subscriptions", ["user_id"])

    op.create_table(
        "notification_preferences",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("account_security", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("ai_generation", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("youtube_studio", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("newsletter_studio", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("social_media", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("billing_credits", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("afrigen_announcements", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", name="uq_notification_preferences_user_id"),
    )

    op.create_table(
        "push_delivery_outbox",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("notification_id", sa.Integer(), sa.ForeignKey("notifications.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="8"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("notification_id", name="uq_push_delivery_outbox_notification_id"),
    )
    op.create_index("ix_push_delivery_outbox_user_id", "push_delivery_outbox", ["user_id"])
    op.create_index("ix_push_delivery_outbox_available_at", "push_delivery_outbox", ["available_at"])
    op.create_index("ix_push_delivery_outbox_status_available", "push_delivery_outbox", ["status", "available_at"])

    op.create_table(
        "push_delivery_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("outbox_id", sa.Integer(), sa.ForeignKey("push_delivery_outbox.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subscription_id", sa.Integer(), sa.ForeignKey("push_subscriptions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("outcome", sa.String(length=20), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=80), nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_push_delivery_attempts_outbox_id", "push_delivery_attempts", ["outbox_id"])
    op.create_index("ix_push_delivery_attempts_subscription_id", "push_delivery_attempts", ["subscription_id"])

    # Supabase defines these API roles, but disposable PostgreSQL and local
    # installations do not. Apply grants/policies only for roles that exist.
    if bind.dialect.name == "postgresql":
        role_rows = bind.execute(sa.text(
            "SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role')"
        )).scalars().all()
        roles = set(role_rows)
        # Protect push_subscriptions whether it was bootstrapped by the
        # legacy application or created by this migration. Existing installs
        # can already have this table without RLS enabled.
        protected_tables = [
            "push_subscriptions",
            "notification_preferences",
            "push_delivery_outbox",
            "push_delivery_attempts",
        ]
        for table in protected_tables:
            op.execute(sa.text(f'ALTER TABLE public."{table}" ENABLE ROW LEVEL SECURITY'))
            if "anon" in roles:
                op.execute(sa.text(f'REVOKE ALL ON TABLE public."{table}" FROM anon'))
                op.execute(sa.text(f'DROP POLICY IF EXISTS "{table}_deny_anon" ON public."{table}"'))
                op.execute(sa.text(
                    f'CREATE POLICY "{table}_deny_anon" ON public."{table}" '
                    'FOR ALL TO anon USING (false) WITH CHECK (false)'
                ))
            if "authenticated" in roles:
                op.execute(sa.text(f'REVOKE ALL ON TABLE public."{table}" FROM authenticated'))
                op.execute(sa.text(f'DROP POLICY IF EXISTS "{table}_deny_authenticated" ON public."{table}"'))
                op.execute(sa.text(
                    f'CREATE POLICY "{table}_deny_authenticated" ON public."{table}" '
                    'FOR ALL TO authenticated USING (false) WITH CHECK (false)'
                ))
            if "service_role" in roles:
                op.execute(sa.text(f'GRANT ALL ON TABLE public."{table}" TO service_role'))
                op.execute(sa.text(f'GRANT USAGE, SELECT ON SEQUENCE public."{table}_id_seq" TO service_role'))
                op.execute(sa.text(f'DROP POLICY IF EXISTS "{table}_service_role_all" ON public."{table}"'))
                op.execute(sa.text(
                    f'CREATE POLICY "{table}_service_role_all" ON public."{table}" '
                    'FOR ALL TO service_role USING (true) WITH CHECK (true)'
                ))


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        for table in ("push_delivery_attempts", "push_delivery_outbox", "notification_preferences"):
            op.execute(sa.text(f'DROP POLICY IF EXISTS "{table}_deny_authenticated" ON public."{table}"'))
            op.execute(sa.text(f'DROP POLICY IF EXISTS "{table}_deny_anon" ON public."{table}"'))
            op.execute(sa.text(f'DROP POLICY IF EXISTS "{table}_service_role_all" ON public."{table}"'))
    op.drop_index("ix_push_delivery_attempts_subscription_id", table_name="push_delivery_attempts")
    op.drop_index("ix_push_delivery_attempts_outbox_id", table_name="push_delivery_attempts")
    op.drop_table("push_delivery_attempts")
    op.drop_index("ix_push_delivery_outbox_status_available", table_name="push_delivery_outbox")
    op.drop_index("ix_push_delivery_outbox_available_at", table_name="push_delivery_outbox")
    op.drop_index("ix_push_delivery_outbox_user_id", table_name="push_delivery_outbox")
    op.drop_table("push_delivery_outbox")
    op.drop_table("notification_preferences")
