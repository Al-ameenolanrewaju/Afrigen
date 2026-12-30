-- Supabase Row-Level Security (RLS) configuration for all Afrigen tables.
-- Safe to run multiple times in Supabase SQL Editor or via Alembic migration.
--
-- Architecture note:
-- Afrigen's Flask backend connects directly to PostgreSQL as the service/owner role
-- and performs all authentication and authorization via Flask-Login + server-side
-- ownership/admin checks. Enabling RLS on every public table prevents unauthorized
-- PostgREST (anon / authenticated) access through Supabase's public API.

DO $$
DECLARE
    tbl TEXT;
    all_tables TEXT[] := ARRAY[
        'alembic_version',
        'users',
        'credit_ledger',
        'website_visits',
        'pricing_config',
        'alert_states',
        'brands',
        'projects',
        'generations',
        'payments',
        'paystack_webhook_logs',
        'telegram_users',
        'saved_prompts',
        'subscribers',
        'newsletter_issues',
        'newsletter_deliveries',
        'user_contents',
        'connected_accounts',
        'service_credentials',
        'publishing_preferences',
        'publishing_logs',
        'publishing_retry_queue',
        'provider_health',
        'blog_posts',
        'email_opt_outs',
        'referrals',
        'distribution_runs',
        'distribution_results',
        'facebook_post_history',
        'provider_logs',
        'campaigns',
        'campaign_tasks',
        'workflows',
        'workflow_tasks',
        'workflow_runs',
        'workflow_assets',
        'campaign_assets',
        'campaign_analytics',
        'newsletter_campaigns',
        'notifications',
        'push_subscriptions',
        'notification_preferences',
        'push_delivery_outbox',
        'push_delivery_attempts',
        'drama_series',
        'drama_characters',
        'drama_episodes',
        'drama_episode_characters',
        'drama_shot_characters',
        'drama_monthly_usage',
        'drama_production_jobs',
        'drama_usage_ledger',
        'movie_projects',
        'movie_characters',
        'movie_scenes',
        'movie_shots',
        'storyboard_frames',
        'movie_audio_tracks',
        'movie_timelines',
        'movie_render_jobs',
        'social_campaigns',
        'social_posts',
        'social_media_assets',
        'social_publishing_jobs',
        'social_analytics',
        'social_automation_settings',
        'ai_content_history',
        'monitoring_snapshots',
        'monitoring_incidents',
        'monitoring_incident_events',
        'monitoring_daily_reports',
        'edu_projects',
        'edu_scenes',
        'edu_scene_assets',
        'edu_project_versions',
        'edu_production_jobs',
        'edu_media_generation_jobs',
        'edu_ai_usage_logs',
        'v2_brands',
        'v2_brand_versions',
        'v2_brand_assets',
        'v2_campaigns',
        'v2_campaign_items',
        'v2_campaign_tasks',
        'v2_campaign_assets',
        'v2_campaign_approvals',
        'v2_campaign_deliveries',
        'v2_campaign_events',
        'v2_social_automation_settings',
        'v2_workflows',
        'v2_workflow_versions',
        'v2_workflow_runs',
        'v2_workflow_steps',
        'v2_workflow_step_attempts',
        'v2_job_outbox',
        'admin_telegram_outbox',
        'faceless_youtube_render_jobs',
        'founding_users_offer',
        'bachs_subscriptions',
        'bachs_webhook_events',
        'bachs_product_cache',
        'bachs_credit_grants',
        'bachs_invoice_payments',
        'retention_interventions'
    ];
    has_service_role BOOLEAN;
    has_anon_role BOOLEAN;
    has_auth_role BOOLEAN;
BEGIN
    SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') INTO has_service_role;
    SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') INTO has_anon_role;
    SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') INTO has_auth_role;

    FOREACH tbl IN ARRAY all_tables LOOP
        IF to_regclass(format('public.%I', tbl)) IS NULL THEN
            CONTINUE;
        END IF;

        -- 1. Enable Row-Level Security on every table.
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', tbl);

        -- 2. Revoke direct table privileges from Supabase public API roles by default.
        IF has_anon_role THEN
            EXECUTE format('REVOKE ALL ON TABLE public.%I FROM anon', tbl);
        END IF;
        IF has_auth_role THEN
            EXECUTE format('REVOKE ALL ON TABLE public.%I FROM authenticated', tbl);
        END IF;

        -- 3. Backend service_role policy (full access for trusted server operations).
        IF has_service_role THEN
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', tbl || '_service_role_all', tbl);
            EXECUTE format(
                'CREATE POLICY %I ON public.%I FOR ALL TO service_role USING (true) WITH CHECK (true)',
                tbl || '_service_role_all',
                tbl
            );
        END IF;

        -- 4. Explicit deny-all policy for anon/authenticated on private tables.
        IF has_anon_role AND tbl <> 'blog_posts' THEN
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', tbl || '_deny_anon', tbl);
            EXECUTE format(
                'CREATE POLICY %I ON public.%I FOR ALL TO anon USING (false) WITH CHECK (false)',
                tbl || '_deny_anon',
                tbl
            );
        END IF;
        IF has_auth_role AND tbl <> 'blog_posts' THEN
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', tbl || '_deny_authenticated', tbl);
            EXECUTE format(
                'CREATE POLICY %I ON public.%I FOR ALL TO authenticated USING (false) WITH CHECK (false)',
                tbl || '_deny_authenticated',
                tbl
            );
        END IF;
    END LOOP;

    -- 5. Public published blog posts are readable via PostgREST only when status = 'published'.
    IF to_regclass('public.blog_posts') IS NOT NULL THEN
        IF has_anon_role THEN
            GRANT SELECT ON TABLE public.blog_posts TO anon;
            DROP POLICY IF EXISTS blog_posts_public_read_anon ON public.blog_posts;
            CREATE POLICY blog_posts_public_read_anon
                ON public.blog_posts
                FOR SELECT
                TO anon
                USING (status = 'published');
        END IF;
        IF has_auth_role THEN
            GRANT SELECT ON TABLE public.blog_posts TO authenticated;
            DROP POLICY IF EXISTS blog_posts_public_read_authenticated ON public.blog_posts;
            CREATE POLICY blog_posts_public_read_authenticated
                ON public.blog_posts
                FOR SELECT
                TO authenticated
                USING (status = 'published');
        END IF;
    END IF;
END $$;
