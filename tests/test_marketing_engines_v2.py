import pytest
from datetime import datetime, timezone, timedelta

from app import app
from models import db, User
from marketing_engines.services import (
    DomainError, create_brand, create_campaign, approve_campaign, schedule_campaign,
)
from marketing_engines.automation import create_validated_workflow, update_validated_workflow, archive_workflow, activate_workflow, fire_workflow
from marketing_engines.campaigns import create_campaign_item, approve_campaign_item, approve_campaign_with_event, queue_campaign_execution, retry_campaign_delivery, create_campaign_task, update_campaign_task, create_campaign_asset, set_campaign_execution_state, campaign_progress, update_campaign_item, cancel_campaign_item, schedule_campaign_item
from marketing_engines.campaign_runner import execute_campaign
from marketing_engines.services import create_brand_asset
from marketing_engines.v2_models import V2Campaign, V2WorkflowRun, V2JobOutbox, V2SocialAutomationSettings
from marketing_engines.v2_execution_models import V2WorkflowStep, V2CampaignDelivery
from marketing_engines.workflow_runner import execute_workflow_run


@pytest.fixture()
def marketing_db():
    app.config.update(TESTING=True)
    with app.app_context():
        db.create_all()
        user = User.query.filter_by(email="marketing-v2-test@example.invalid").first()
        if user is None:
            user = User(
                username="marketing_v2_test",
                email="marketing-v2-test@example.invalid",
                password="not-a-real-password",
            )
            db.session.add(user)
            db.session.commit()
        yield user
        db.session.rollback()
        # Remove only test-owned v2 rows; never drop shared application tables.
        from marketing_engines.v2_models import (
            V2Brand, V2BrandVersion, V2BrandAsset, V2Campaign, V2CampaignItem, V2CampaignTask, V2CampaignAsset,
            V2Workflow, V2WorkflowVersion, V2WorkflowRun, V2JobOutbox, V2SocialAutomationSettings,
            V2LegacyImportMap,
        )
        from marketing_engines.v2_execution_models import (
            V2CampaignApproval, V2CampaignDelivery, V2CampaignEvent,
            V2WorkflowStep, V2WorkflowStepAttempt,
        )
        tenant_id = user.id
        V2LegacyImportMap.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        campaign_ids = db.session.query(V2Campaign.id).filter_by(tenant_id=tenant_id)
        item_ids = db.session.query(V2CampaignItem.id).filter(V2CampaignItem.campaign_id.in_(campaign_ids))
        workflow_ids = db.session.query(V2Workflow.id).filter_by(tenant_id=tenant_id)
        run_ids = db.session.query(V2WorkflowRun.id).filter(V2WorkflowRun.tenant_id == tenant_id)
        step_ids = db.session.query(V2WorkflowStep.id).filter(V2WorkflowStep.run_id.in_(run_ids))
        V2WorkflowStepAttempt.query.filter(V2WorkflowStepAttempt.step_id.in_(step_ids)).delete(synchronize_session=False)
        V2WorkflowStep.query.filter(V2WorkflowStep.run_id.in_(run_ids)).delete(synchronize_session=False)
        V2JobOutbox.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        V2SocialAutomationSettings.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        V2WorkflowRun.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        V2WorkflowVersion.query.filter(V2WorkflowVersion.workflow_id.in_(workflow_ids)).delete(synchronize_session=False)
        V2Workflow.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        V2CampaignDelivery.query.filter(V2CampaignDelivery.campaign_item_id.in_(item_ids)).delete(synchronize_session=False)
        V2CampaignApproval.query.filter(V2CampaignApproval.campaign_id.in_(campaign_ids)).delete(synchronize_session=False)
        V2CampaignEvent.query.filter(V2CampaignEvent.campaign_id.in_(campaign_ids)).delete(synchronize_session=False)
        V2CampaignAsset.query.filter(V2CampaignAsset.campaign_id.in_(campaign_ids)).delete(synchronize_session=False)
        V2CampaignTask.query.filter(V2CampaignTask.campaign_id.in_(campaign_ids)).delete(synchronize_session=False)
        V2CampaignItem.query.filter(V2CampaignItem.campaign_id.in_(campaign_ids)).delete(synchronize_session=False)
        V2Campaign.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        brand_ids = db.session.query(V2Brand.id).filter_by(tenant_id=tenant_id)
        V2BrandAsset.query.filter(V2BrandAsset.brand_id.in_(brand_ids)).delete(synchronize_session=False)
        V2BrandVersion.query.filter(V2BrandVersion.brand_id.in_(brand_ids)).delete(synchronize_session=False)
        V2Brand.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        db.session.commit()


def test_brand_versions_are_snapshotted_in_campaign(marketing_db):
    user = marketing_db
    with app.app_context():
        brand, first = create_brand(
            tenant_id=user.id,
            name="Test brand",
            voice={"tone": "clear"},
            identity={"primary_color": "#111111"},
        )
        campaign = create_campaign(
            tenant_id=user.id,
            title="Launch",
            objective="Introduce a new product",
            brand_id=brand.id,
        )
        assert campaign.brand_version_id == first.id
        assert campaign.brand_snapshot["voice"]["tone"] == "clear"
        _, second = create_brand_version_for_test(user.id, brand.id)
        assert second.version == 2
        assert campaign.brand_snapshot["identity"]["primary_color"] == "#111111"


def create_brand_version_for_test(tenant_id, brand_id):
    from marketing_engines.services import create_brand_version
    return create_brand_version(
        tenant_id=tenant_id,
        brand_id=brand_id,
        voice={"tone": "confident"},
    )


def test_campaign_requires_approval_before_scheduling(marketing_db):
    user = marketing_db
    with app.app_context():
        campaign = create_campaign(
            tenant_id=user.id, title="Draft", objective="Test scheduling"
        )
        with pytest.raises(DomainError):
            schedule_campaign(
                tenant_id=user.id,
                campaign_id=campaign.id,
                scheduled_at=__import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc
                ) + __import__("datetime").timedelta(hours=1),
            )
        approved = approve_campaign(tenant_id=user.id, campaign_id=campaign.id)
        assert approved.status == "approved"


def test_brand_and_campaign_tenant_isolation(marketing_db):
    user = marketing_db
    with app.app_context():
        brand, _ = create_brand(tenant_id=user.id, name="Private brand")
        with pytest.raises(DomainError):
            create_campaign(
                tenant_id=user.id + 999999,
                title="Intrusion",
                objective="Should not see brand",
                brand_id=brand.id,
            )


def test_workflow_run_is_idempotent(marketing_db):
    user = marketing_db
    definition = {
        "trigger": {"type": "manual"},
        "steps": [{"key": "draft-copy", "type": "generate_text", "config": {"prompt": "hello"}}],
    }
    with app.app_context():
        workflow, _ = create_validated_workflow(
            tenant_id=user.id, name="Draft copy", definition=definition
        )
        activate_workflow(tenant_id=user.id, workflow_id=workflow.id)
        first, created = fire_workflow(
            tenant_id=user.id, workflow_id=workflow.id,
            trigger_payload={"source": "test"}, idempotency_key="marketing-v2-test-run",
        )
        again, created_again = fire_workflow(
            tenant_id=user.id, workflow_id=workflow.id,
            trigger_payload={"source": "test"}, idempotency_key="marketing-v2-test-run",
        )
        assert created is True
        assert created_again is False
        assert first.id == again.id
        assert V2WorkflowRun.query.filter_by(
            idempotency_key="marketing-v2-test-run"
        ).count() == 1



def test_campaign_approval_and_provider_delivery(marketing_db):
    user = marketing_db
    with app.app_context():
        campaign = create_campaign(
            tenant_id=user.id, title="Campaign delivery",
            objective="Publish approved launch message",
        )
        approve_campaign_with_event(
            tenant_id=user.id, campaign_id=campaign.id, actor_id=user.id,
        )
        item = create_campaign_item(
            tenant_id=user.id, campaign_id=campaign.id,
            channel="facebook", content_kind="post",
            content={"caption": "A reviewed campaign post"},
        )
        approve_campaign_item(tenant_id=user.id, item_id=item.id)
        queue_campaign_execution(tenant_id=user.id, campaign_id=campaign.id)
        db.session.commit()

        def publisher(tenant_id, content, idempotency_key, brand_snapshot):
            assert tenant_id == user.id
            assert content["caption"] == "A reviewed campaign post"
            assert idempotency_key.startswith("campaign-item:")
            return {"ok": True, "id": "remote-123"}

        result = execute_campaign(
            campaign_id=campaign.id, publisher_handlers={"facebook": publisher}
        )
        assert result.status == "completed"
        assert item.status == "published"


def test_brand_asset_rejects_non_https_url(marketing_db):
    user = marketing_db
    with app.app_context():
        brand, _ = create_brand(tenant_id=user.id, name="Asset test")
        with pytest.raises(DomainError):
            create_brand_asset(
                tenant_id=user.id, brand_id=brand.id,
                asset_kind="logo", storage_url="http://example.com/logo.png",
            )



def test_workflow_condition_can_skip_action(marketing_db):
    user = marketing_db
    definition = {
        "trigger": {"type": "manual"},
        "steps": [{
            "key": "conditional-copy",
            "type": "generate_text",
            "config": {
                "prompt": "This must not run",
                "when": {"path": "trigger.enabled", "operator": "equals", "value": True},
            },
        }],
    }
    with app.app_context():
        workflow, _ = create_validated_workflow(
            tenant_id=user.id, name="Conditional workflow", definition=definition
        )
        activate_workflow(tenant_id=user.id, workflow_id=workflow.id)
        run, _ = fire_workflow(
            tenant_id=user.id, workflow_id=workflow.id,
            trigger_payload={"enabled": False},
            idempotency_key="marketing-v2-condition-run",
        )
        db.session.commit()

        def must_not_run(*_args):
            raise AssertionError("Conditionally skipped action was executed.")

        completed = execute_workflow_run(
            run_id=run.id, handlers={"generate_text": must_not_run},
            worker_id="test-worker",
        )
        step = V2WorkflowStep.query.filter_by(run_id=run.id, step_key="conditional-copy").one()
        assert completed.status == "succeeded"
        assert step.status == "skipped"



def test_scheduled_workflow_creates_delayed_outbox_job(marketing_db):
    user = marketing_db
    scheduled_at = datetime.now(timezone.utc) + timedelta(hours=1)
    definition = {
        "trigger": {"type": "schedule", "at": scheduled_at.isoformat()},
        "steps": [{"key": "scheduled-copy", "type": "generate_text", "config": {"prompt": "Prepare a campaign summary"}}],
    }
    with app.app_context():
        workflow, _ = create_validated_workflow(
            tenant_id=user.id, name="Scheduled workflow", definition=definition
        )
        activate_workflow(tenant_id=user.id, workflow_id=workflow.id)
        run = V2WorkflowRun.query.filter_by(workflow_id=workflow.id).one()
        job = next(
            row for row in V2JobOutbox.query.filter_by(tenant_id=user.id, topic="workflow.execute").all()
            if row.payload.get("run_id") == run.id
        )
        assert workflow.status == "active"
        assert run.status == "queued"
        assert job.available_at is not None



def test_campaign_delivery_retry_requires_explicit_confirmation(marketing_db):
    user = marketing_db
    with app.app_context():
        campaign = create_campaign(
            tenant_id=user.id, title="Retry review",
            objective="Avoid duplicate posting",
        )
        item = create_campaign_item(
            tenant_id=user.id, campaign_id=campaign.id,
            channel="facebook", content_kind="post",
            content={"caption": "Review before retry"},
        )
        delivery = V2CampaignDelivery(
            tenant_id=user.id, campaign_item_id=item.id, provider="facebook",
            status="failed", idempotency_key=f"test-delivery:{item.id}",
            response_metadata={}, attempts=1,
        )
        db.session.add(delivery)
        db.session.commit()

        with pytest.raises(DomainError):
            retry_campaign_delivery(
                tenant_id=user.id, campaign_id=campaign.id, item_id=item.id,
                confirmed_not_published=False,
            )
        campaign, item, delivery = retry_campaign_delivery(
            tenant_id=user.id, campaign_id=campaign.id, item_id=item.id,
            confirmed_not_published=True,
        )
        assert campaign.status == "approved"
        assert item.status == "approved"
        assert delivery.status == "pending"


def test_brand_api_returns_and_partially_updates_full_profile(marketing_db):
    user = marketing_db
    with app.app_context():
        brand, _ = create_brand(
            tenant_id=user.id,
            name="Full profile",
            identity={
                "logo_url": "https://cdn.example.invalid/logo.png",
                "primary_color": "#112233",
                "secondary_color": "#445566",
                "accent_color": "#778899",
                "typography": "Inter",
                "website": "https://example.invalid",
                "social_links": {"linkedin": "https://linkedin.com/company/example"},
            },
            voice={"voice": "clear", "tone": "confident", "custom_instructions": "Avoid hype."},
            audience={"industry": "technology", "country": "Nigeria", "target_audience": "SMBs", "languages": ["English", "Yoruba"]},
            channels={"preferred": ["facebook", "linkedin"], "default_ai_models": {"text": "provider-a"}},
            guidelines={"mission": "Make tools accessible.", "vision": "Better creative access.", "keywords": ["simple"], "negative_keywords": ["misleading"], "preferred_art_style": "editorial", "preferred_video_style": "documentary", "voice_preference": "warm"},
        )
        db.session.commit()
        brand_id = brand.id

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True

    base = "/api/v2/marketing/brands/" + brand_id
    before = client.get(base)
    assert before.status_code == 200
    profile = before.get_json()["brand"]
    assert profile["identity"]["primary_color"] == "#112233"
    assert profile["voice"]["custom_instructions"] == "Avoid hype."
    assert profile["audience"]["languages"] == ["English", "Yoruba"]
    assert profile["guidelines"]["negative_keywords"] == ["misleading"]

    updated = client.patch(base, json={"identity": {"primary_color": "#ABCDEF"}})
    assert updated.status_code == 200
    after = client.get(base).get_json()["brand"]
    assert after["identity"]["primary_color"] == "#ABCDEF"
    assert after["identity"]["secondary_color"] == "#445566"
    assert after["identity"]["logo_url"] == "https://cdn.example.invalid/logo.png"
    assert after["voice"]["tone"] == "confident"
    assert after["guidelines"]["mission"] == "Make tools accessible."

    archived = client.post(base + "/archive")
    assert archived.status_code == 200
    assert archived.get_json()["status"] == "archived"
    assert client.get(base).status_code == 404


def test_production_campaign_tasks_progress_and_assets(marketing_db):
    user = marketing_db
    with app.app_context():
        campaign = create_campaign(
            tenant_id=user.id, title="Production plan",
            objective="Create a launch package",
            brief={"campaign_type": "production", "business_goal": "Launch"},
        )
        task = create_campaign_task(
            tenant_id=user.id, campaign_id=campaign.id, name="Research",
            task_type="research", provider="internal", priority=1,
            input_payload={"query": "market landscape"},
        )
        with pytest.raises(DomainError):
            queue_campaign_execution(tenant_id=user.id, campaign_id=campaign.id)
        with pytest.raises(DomainError):
            schedule_campaign(
                tenant_id=user.id, campaign_id=campaign.id,
                scheduled_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        approve_campaign(tenant_id=user.id, campaign_id=campaign.id)
        update_campaign_task(
            tenant_id=user.id, campaign_id=campaign.id, task_id=task.id,
            status="running", progress=45,
        )
        asset = create_campaign_asset(
            tenant_id=user.id, campaign_id=campaign.id, task_id=task.id,
            asset_type="text", title="Research summary", content="Findings",
            metadata={"source_count": 3}, provider="test",
        )
        progress = campaign_progress(user.id, campaign.id)
        assert progress["progress"] == 45
        assert progress["current_task"] == "Research"
        assert progress["remaining_tasks"] == 1
        assert asset.task_id == task.id

        update_campaign_task(
            tenant_id=user.id, campaign_id=campaign.id, task_id=task.id,
            status="completed", result_payload={"summary": "done"},
        )
        progress = campaign_progress(user.id, campaign.id)
        assert progress["progress"] == 100
        assert progress["completed_tasks"] == 1
        assert progress["remaining_tasks"] == 0
        assert campaign.status == "completed"


def test_campaign_task_state_machine_rejects_invalid_transition(marketing_db):
    user = marketing_db
    with app.app_context():
        campaign = create_campaign(tenant_id=user.id, title="States", objective="Test")
        task = create_campaign_task(
            tenant_id=user.id, campaign_id=campaign.id, name="Copy",
            task_type="social_copy",
        )
        update_campaign_task(
            tenant_id=user.id, campaign_id=campaign.id, task_id=task.id,
            status="running",
        )
        update_campaign_task(
            tenant_id=user.id, campaign_id=campaign.id, task_id=task.id,
            status="completed",
        )
        with pytest.raises(DomainError):
            update_campaign_task(
                tenant_id=user.id, campaign_id=campaign.id, task_id=task.id,
                status="running",
            )


def test_campaign_assets_require_https_and_owned_parent(marketing_db):
    user = marketing_db
    with app.app_context():
        campaign = create_campaign(tenant_id=user.id, title="Assets", objective="Test")
        with pytest.raises(DomainError):
            create_campaign_asset(
                tenant_id=user.id, campaign_id=campaign.id,
                asset_type="image", file_url="http://example.invalid/image.png",
            )
        with pytest.raises(DomainError):
            create_campaign_asset(
                tenant_id=user.id + 1, campaign_id=campaign.id,
                asset_type="text", content="No cross-tenant access",
            )


def test_campaign_pause_resume_cancel_lifecycle(marketing_db):
    user = marketing_db
    with app.app_context():
        campaign = create_campaign(tenant_id=user.id, title="Lifecycle", objective="Test")
        approve_campaign(tenant_id=user.id, campaign_id=campaign.id)
        campaign.status = "running"
        db.session.flush()
        paused = set_campaign_execution_state(
            tenant_id=user.id, campaign_id=campaign.id, action="pause",
        )
        assert paused.status == "paused"
        resumed = set_campaign_execution_state(
            tenant_id=user.id, campaign_id=campaign.id, action="resume",
        )
        assert resumed.status == "running"
        resume_job = V2JobOutbox.query.filter_by(
            tenant_id=user.id, topic="campaign.execute", status="pending"
        ).filter(V2JobOutbox.dedupe_key.like(f"campaign.execute:{campaign.id}:resume:%")).first()
        assert resume_job is not None
        cancelled = set_campaign_execution_state(
            tenant_id=user.id, campaign_id=campaign.id, action="cancel",
        )
        assert cancelled.status == "cancelled"
        with pytest.raises(DomainError):
            set_campaign_execution_state(
                tenant_id=user.id, campaign_id=campaign.id, action="resume",
            )


def test_social_campaign_item_edit_approval_schedule_and_cancel(marketing_db):
    user = marketing_db
    with app.app_context():
        campaign = create_campaign(
            tenant_id=user.id, title="Social launch",
            objective="Promote the launch",
            brief={"campaign_type": "social", "platforms": ["facebook", "linkedin"],
                   "target_audience": "Small businesses", "content_strategy": "Teach then invite"},
        )
        item = create_campaign_item(
            tenant_id=user.id, campaign_id=campaign.id, channel="facebook",
            content_kind="post", content={"caption": "Draft one"},
        )
        edited = update_campaign_item(
            tenant_id=user.id, item_id=item.id,
            content={"caption": "Revised copy", "hashtags": "#launch"},
        )
        assert edited.content["caption"] == "Revised copy"
        approve_campaign(tenant_id=user.id, campaign_id=campaign.id)
        approve_campaign_item(tenant_id=user.id, item_id=item.id)
        another = create_campaign_item(
            tenant_id=user.id, campaign_id=campaign.id, channel="linkedin",
            content_kind="post", content={"caption": "Cancel this"},
        )
        future = datetime.now(timezone.utc) + timedelta(hours=2)
        scheduled_campaign, scheduled_item = schedule_campaign_item(
            tenant_id=user.id, item_id=item.id, scheduled_at=future,
        )
        assert scheduled_campaign.status == "scheduled"
        assert scheduled_item.status == "scheduled"
        job = V2JobOutbox.query.filter_by(
            tenant_id=user.id, topic="campaign.execute",
        ).filter(V2JobOutbox.dedupe_key.like(f"campaign.execute:{campaign.id}:item-schedule:%")).one()
        stored_schedule = job.available_at.replace(tzinfo=timezone.utc) if job.available_at.tzinfo is None else job.available_at
        assert abs((stored_schedule - future).total_seconds()) < 1

        cancelled = cancel_campaign_item(tenant_id=user.id, item_id=another.id)
        assert cancelled.status == "cancelled"


def test_future_social_item_is_not_published_early(marketing_db):
    user = marketing_db
    with app.app_context():
        campaign = create_campaign(
            tenant_id=user.id, title="Timed social", objective="Timed release",
            brief={"campaign_type": "social"},
        )
        approve_campaign(tenant_id=user.id, campaign_id=campaign.id)
        item = create_campaign_item(
            tenant_id=user.id, campaign_id=campaign.id, channel="facebook",
            content_kind="post", content={"caption": "Not yet"},
        )
        approve_campaign_item(tenant_id=user.id, item_id=item.id)
        item.status = "scheduled"
        item.scheduled_at = datetime.now(timezone.utc) + timedelta(hours=1)
        campaign.status = "scheduled"
        db.session.commit()

        def must_not_publish(*_args):
            raise AssertionError("Future item was published early.")

        result = execute_campaign(
            campaign_id=campaign.id, publisher_handlers={"facebook": must_not_publish},
        )
        assert result.status == "scheduled"
        assert item.status == "scheduled"
        scheduled_job = V2JobOutbox.query.filter_by(
            tenant_id=user.id, topic="campaign.execute",
        ).filter(V2JobOutbox.dedupe_key.like(f"campaign.execute:{campaign.id}:item-schedule:%")).one()
        stored_schedule = scheduled_job.available_at.replace(tzinfo=timezone.utc) if scheduled_job.available_at.tzinfo is None else scheduled_job.available_at
        expected_schedule = item.scheduled_at.replace(tzinfo=timezone.utc) if item.scheduled_at.tzinfo is None else item.scheduled_at
        assert abs((stored_schedule - expected_schedule).total_seconds()) < 1


def test_social_automation_preferences_validation_and_emergency_pause(marketing_db):
    from marketing_engines.social_settings import (
        get_or_create_social_settings, update_social_settings, serialize_social_settings,
    )
    user = marketing_db
    with app.app_context():
        settings = get_or_create_social_settings(user.id)
        assert settings.emergency_paused is False
        updated = update_social_settings(tenant_id=user.id, data={
            "enabled": True,
            "channel_enabled": {"facebook": True, "linkedin": False},
            "daily_limits": {"facebook": 2, "linkedin": 0},
            "posting_hours": [6, 15],
            "timezone_name": "Africa/Lagos",
            "pillar_ratios": {
                "education": 30, "demo": 20, "industry_insights": 10,
                "product_updates": 10, "community": 10, "case_study": 10, "promotion": 10,
            },
            "media_generation": {"image": True, "video": False},
            "monthly_video_budget": 0,
            "notifications": {"on_publish": False, "on_failure": True},
        })
        payload = serialize_social_settings(updated)
        assert payload["channel_enabled"]["linkedin"] is False
        assert payload["daily_limits"]["facebook"] == 2
        assert payload["posting_hours"] == [6, 15]
        assert payload["media_generation"]["video"] is False
        assert payload["monthly_video_budget"] == 0

        update_social_settings(tenant_id=user.id, data={"emergency_paused": True})
        assert V2SocialAutomationSettings.query.filter_by(tenant_id=user.id).one().emergency_paused is True

        campaign = create_campaign(
            tenant_id=user.id, title="Pause protected campaign", objective="Do not publish while paused",
            brief={"campaign_type": "social"},
        )
        approve_campaign(tenant_id=user.id, campaign_id=campaign.id)
        item = create_campaign_item(
            tenant_id=user.id, campaign_id=campaign.id, channel="facebook",
            content_kind="post", content={"caption": "Hold this post"},
        )
        approve_campaign_item(tenant_id=user.id, item_id=item.id)
        campaign.status = "running"
        db.session.commit()
        paused_campaign = execute_campaign(
            campaign_id=campaign.id, publisher_handlers={"facebook": lambda *_: {"ok": True}},
        )
        assert paused_campaign.status == "paused"
        assert item.status == "approved"

        update_social_settings(tenant_id=user.id, data={"emergency_paused": False})
        assert V2Campaign.query.filter_by(id=campaign.id).one().status == "running"
        resume_job = V2JobOutbox.query.filter_by(
            tenant_id=user.id, topic="campaign.execute", status="pending",
        ).filter(V2JobOutbox.dedupe_key.like(f"campaign.execute:{campaign.id}:settings-resume:%")).first()
        assert resume_job is not None

        with pytest.raises(DomainError):
            update_social_settings(tenant_id=user.id, data={"pillar_ratios": {"education": 70}})
        with pytest.raises(DomainError):
            update_social_settings(tenant_id=user.id, data={"daily_limits": {"facebook": -1}})
        with pytest.raises(DomainError):
            update_social_settings(tenant_id=user.id, data={"timezone_name": "Not/A_Timezone"})


def test_social_daily_limit_defers_publication_to_next_local_day(marketing_db):
    from marketing_engines.social_settings import get_or_create_social_settings
    user = marketing_db
    with app.app_context():
        settings = get_or_create_social_settings(user.id)
        settings.daily_limits = {"facebook": 0}
        campaign = create_campaign(
            tenant_id=user.id, title="Daily limit", objective="Respect posting quota",
            brief={"campaign_type": "social"},
        )
        approve_campaign(tenant_id=user.id, campaign_id=campaign.id)
        item = create_campaign_item(
            tenant_id=user.id, campaign_id=campaign.id, channel="facebook",
            content_kind="post", content={"caption": "Wait until tomorrow"},
        )
        approve_campaign_item(tenant_id=user.id, item_id=item.id)
        db.session.commit()

        def must_not_publish(*_args):
            raise AssertionError("Daily limit was exceeded.")

        result = execute_campaign(
            campaign_id=campaign.id, publisher_handlers={"facebook": must_not_publish},
        )
        assert result.status == "scheduled"
        assert item.status == "scheduled"
        assert item.scheduled_at is not None
        scheduled_at = item.scheduled_at.replace(tzinfo=timezone.utc) if item.scheduled_at.tzinfo is None else item.scheduled_at
        assert scheduled_at > datetime.now(timezone.utc)


def test_workflow_validator_accepts_legacy_supported_creative_actions(marketing_db):
    from marketing_engines.automation import validate_definition
    definition = {
        "trigger": {"type": "manual"},
        "steps": [
            {"key": "copy", "type": "generate_text", "config": {"prompt": "Write launch copy"}},
            {"key": "image", "type": "generate_image", "config": {"prompt": "A product image"}},
            {"key": "video", "type": "generate_video", "config": {"prompt": "A short product film"}},
            {"key": "voice", "type": "generate_voice", "config": {"prompt": "Narrate this message"}},
            {"key": "assistant", "type": "ai_assistant", "config": {"prompt": "Review the plan"}},
            {"key": "refine", "type": "prompt_refinement", "config": {"prompt": "Improve this prompt"}},
        ],
    }
    normalized = validate_definition(definition)
    assert [step["type"] for step in normalized["steps"]] == [
        "generate_text", "generate_image", "generate_video",
        "generate_voice", "ai_assistant", "prompt_refinement",
    ]


def test_uncertain_generation_action_is_not_replayed_after_worker_loss(marketing_db):
    user = marketing_db
    definition = {
        "trigger": {"type": "manual"},
        "steps": [{"key": "video", "type": "generate_video", "config": {"prompt": "Generate a short video"}}],
    }
    with app.app_context():
        workflow, _ = create_validated_workflow(
            tenant_id=user.id, name="No duplicate video", definition=definition,
        )
        activate_workflow(tenant_id=user.id, workflow_id=workflow.id)
        run, _ = fire_workflow(
            tenant_id=user.id, workflow_id=workflow.id, trigger_payload={},
            idempotency_key="workflow-video-uncertain-test",
        )
        step = V2WorkflowStep(
            run_id=run.id, step_key="video", step_type="generate_video",
            position=0, status="running", input_payload={"prompt": "Generate a short video"},
            output_payload={}, idempotency_key=f"workflow-step:{run.id}:video",
        )
        db.session.add(step)
        db.session.commit()

        def must_not_generate(*_args):
            raise AssertionError("Uncertain video generation must not be replayed.")

        result = execute_workflow_run(
            run_id=run.id, handlers={"generate_video": must_not_generate},
            worker_id="recovery-worker",
        )
        assert result.status == "failed"
        assert result.last_error_code == "ACTION_OUTCOME_UNKNOWN"
        assert "Automatic replay is blocked" in result.last_error_message
        assert step.status == "failed"
        replay = execute_workflow_run(
            run_id=run.id, handlers={"generate_video": must_not_generate},
            worker_id="manual-retry-attempt",
        )
        assert replay.status == "failed"


def test_recurring_daily_workflow_enqueues_next_run_after_success(marketing_db):
    user = marketing_db
    definition = {
        "trigger": {"type": "daily", "time": "07:30", "timezone": "Africa/Lagos"},
        "steps": [{"key": "daily-copy", "type": "generate_text", "config": {"prompt": "Prepare today's campaign copy"}}],
    }
    with app.app_context():
        workflow, _ = create_validated_workflow(
            tenant_id=user.id, name="Daily marketing", definition=definition,
        )
        activate_workflow(tenant_id=user.id, workflow_id=workflow.id)
        first = V2WorkflowRun.query.filter_by(workflow_id=workflow.id).one()
        assert first.status == "queued"
        first_available = first.available_at.replace(tzinfo=timezone.utc) if first.available_at.tzinfo is None else first.available_at
        assert first_available > datetime.now(timezone.utc)

        result = execute_workflow_run(
            run_id=first.id,
            handlers={"generate_text": lambda *_args: {"text": "Today's copy"}},
            worker_id="recurring-test-worker",
        )
        assert result.status == "succeeded"
        runs = V2WorkflowRun.query.filter_by(workflow_id=workflow.id).order_by(V2WorkflowRun.created_at.asc()).all()
        assert len(runs) == 2
        assert runs[1].status == "queued"
        next_available = runs[1].available_at.replace(tzinfo=timezone.utc) if runs[1].available_at.tzinfo is None else runs[1].available_at
        assert next_available > first_available
        assert next_available > datetime.now(timezone.utc)


def test_monthly_schedule_clamps_to_last_day_of_short_month(marketing_db):
    from marketing_engines.automation import next_scheduled_occurrence
    after = datetime(2027, 1, 31, 12, 0, tzinfo=timezone.utc)
    next_at = next_scheduled_occurrence({
        "frequency": "monthly", "day_of_month": 31,
        "time": "09:00", "timezone": "Africa/Lagos",
    }, after=after)
    local = next_at.astimezone(__import__("zoneinfo").ZoneInfo("Africa/Lagos"))
    assert local.year == 2027
    assert local.month == 2
    assert local.day == 28
    assert local.hour == 9


def test_workflow_run_detail_returns_generated_step_output(marketing_db):
    user = marketing_db
    with app.app_context():
        workflow, _ = create_validated_workflow(
            tenant_id=user.id, name="Output details",
            definition={"trigger": {"type": "manual"}, "steps": [
                {"key": "copy", "type": "generate_text", "config": {"prompt": "Write a line"}},
            ]},
        )
        activate_workflow(tenant_id=user.id, workflow_id=workflow.id)
        run, _ = fire_workflow(
            tenant_id=user.id, workflow_id=workflow.id, trigger_payload={},
            idempotency_key="workflow-run-detail-test",
        )
        execute_workflow_run(
            run_id=run.id, handlers={"generate_text": lambda *_args: {"text": "Saved output"}},
            worker_id="detail-test-worker",
        )
        workflow_id = workflow.id
        run_id = run.id

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True
    response = client.get(f"/api/v2/marketing/workflows/{workflow_id}/runs/{run_id}")
    assert response.status_code == 200
    detail = response.get_json()["run"]
    assert detail["steps"][0]["output"]["text"] == "Saved output"


def test_failed_external_generation_action_is_not_automatically_retried(marketing_db):
    user = marketing_db
    definition = {
        "trigger": {"type": "manual"},
        "steps": [{"key": "copy", "type": "generate_text", "config": {"prompt": "Generate copy"}}],
    }
    with app.app_context():
        workflow, _ = create_validated_workflow(
            tenant_id=user.id, name="No retry after generation failure", definition=definition,
        )
        activate_workflow(tenant_id=user.id, workflow_id=workflow.id)
        run, _ = fire_workflow(
            tenant_id=user.id, workflow_id=workflow.id, trigger_payload={},
            idempotency_key="workflow-generation-failure-test",
        )
        calls = {"count": 0}

        def fail_once(*_args):
            calls["count"] += 1
            raise ValueError("Provider timed out with unknown outcome.")

        failed = execute_workflow_run(
            run_id=run.id, handlers={"generate_text": fail_once},
            worker_id="generation-failure-worker",
        )
        assert failed.status == "failed"
        assert calls["count"] == 1

        def must_not_retry(*_args):
            raise AssertionError("Failed external action was replayed.")

        replay = execute_workflow_run(
            run_id=run.id, handlers={"generate_text": must_not_retry},
            worker_id="generation-replay-worker",
        )
        assert replay.status == "failed"
        assert calls["count"] == 1


def test_workflow_edits_create_immutable_versions_and_archive_pending_runs(marketing_db):
    user = marketing_db
    first_definition = {
        "trigger": {"type": "manual"},
        "steps": [{"key": "copy", "type": "generate_text", "config": {"prompt": "First version"}}],
    }
    second_definition = {
        "trigger": {"type": "manual"},
        "steps": [{"key": "copy", "type": "generate_text", "config": {"prompt": "Second version"}}],
    }
    with app.app_context():
        workflow, first_version = create_validated_workflow(
            tenant_id=user.id, name="Versioned workflow", definition=first_definition,
        )
        updated, second_version = update_validated_workflow(
            tenant_id=user.id, workflow_id=workflow.id, name="Versioned workflow v2",
            definition=second_definition,
        )
        assert updated.current_version == 2
        assert first_version.definition["steps"][0]["config"]["prompt"] == "First version"
        assert second_version.definition["steps"][0]["config"]["prompt"] == "Second version"

        activate_workflow(tenant_id=user.id, workflow_id=workflow.id)
        with pytest.raises(DomainError):
            update_validated_workflow(
                tenant_id=user.id, workflow_id=workflow.id,
                name=None, definition=first_definition,
            )
        queued, _ = fire_workflow(
            tenant_id=user.id, workflow_id=workflow.id, trigger_payload={},
            idempotency_key="archive-workflow-run-test",
        )
        archived = archive_workflow(tenant_id=user.id, workflow_id=workflow.id)
        assert archived.status == "archived"
        assert V2WorkflowRun.query.filter_by(id=queued.id).one().status == "cancelled"


def test_legacy_workflow_compatibility_maps_only_verified_actions():
    from types import SimpleNamespace
    from marketing_engines.legacy_compat import _workflow_compatibility

    workflow = SimpleNamespace(
        legacy_id="legacy-manual-1",
        name="Manual content workflow",
        trigger="manual",
        tasks=[
            SimpleNamespace(
                node_index=0, task_type="generate_content",
                node_config='{"type":"generate_content","prompt":"Draft copy"}',
            ),
            SimpleNamespace(
                node_index=1, task_type="image_generation",
                node_config='{"type":"image_generation","prompt":"Create a visual"}',
            ),
        ],
    )
    result = _workflow_compatibility(workflow)
    assert result["supported_actions"] == ["generate_text", "generate_image"]
    assert result["unsupported_nodes"] == []
    assert result["import_ready"] is True


def test_legacy_recurring_workflow_requires_explicit_schedule_details():
    from types import SimpleNamespace
    from marketing_engines.legacy_compat import _workflow_compatibility

    workflow = SimpleNamespace(
        legacy_id="legacy-weekly-1",
        name="Weekly workflow",
        trigger="weekly",
        tasks=[SimpleNamespace(
            node_index=0, task_type="generate_image",
            node_config='{"type":"generate_image","prompt":"Weekly visual"}',
        )],
    )
    result = _workflow_compatibility(workflow)
    assert result["trigger_supported"] is True
    assert result["schedule_requires_explicit_time_and_timezone"] is True
    assert result["import_ready"] is False
    assert "explicit local time" in result["note"]


def test_legacy_workflow_compatibility_blocks_unknown_nodes():
    from types import SimpleNamespace
    from marketing_engines.legacy_compat import _workflow_compatibility

    workflow = SimpleNamespace(
        legacy_id="legacy-unsupported-1",
        name="Unsupported workflow",
        trigger="manual",
        tasks=[SimpleNamespace(
            node_index=2, task_type="notify_email",
            node_config='{"type":"notify_email"}',
        )],
    )
    result = _workflow_compatibility(workflow)
    assert result["import_ready"] is False
    assert result["unsupported_nodes"][0]["legacy_type"] == "notify_email"


def test_legacy_import_preview_is_tenant_scoped_and_read_only(marketing_db):
    from models import Brand, Campaign, CampaignTask, Workflow, WorkflowTask
    user = marketing_db
    with app.app_context():
        brand = Brand(
            user_id=user.id, name="Legacy brand", primary_color="#111111",
            custom_instructions="Keep this legacy field",
        )
        db.session.add(brand)
        db.session.flush()
        campaign = Campaign(
            user_id=user.id, brand_id=brand.id, title="Legacy production plan",
            goal="Prepare a launch", business_goal="Launch safely",
        )
        db.session.add(campaign)
        db.session.flush()
        db.session.add(CampaignTask(
            campaign_id=campaign.id, name="Prepare assets", task_type="asset_creation",
            provider="manual", status="pending", priority=2,
        ))
        workflow = Workflow(
            legacy_id="legacy-preview-manual-test", user_id=user.id,
            brand_id=brand.id, campaign_id=campaign.id, name="Legacy manual flow",
            trigger="manual", status="pending",
        )
        db.session.add(workflow)
        db.session.flush()
        db.session.add(WorkflowTask(
            workflow_id=workflow.id, task_type="generate_content",
            node_index=0, node_config='{"type":"generate_content","prompt":"Draft"}',
            internal_id="task_1",
        ))
        db.session.commit()
        original_brand_name = brand.name
        original_campaign_goal = campaign.goal

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True
    response = client.get("/api/v2/marketing/legacy-import/preview")
    assert response.status_code == 200
    inventory = response.get_json()["inventory"]
    assert inventory["read_only"] is True
    assert inventory["legacy_records"]["brands"] >= 1
    assert inventory["legacy_records"]["production_campaigns"] >= 1
    assert inventory["legacy_records"]["production_tasks"] >= 1
    assert inventory["workflow_summary"]["import_ready"] >= 1
    reconciliation = inventory["reconciliation"]
    assert reconciliation["read_only"] is True
    assert reconciliation["tables"]["brands"]["not_yet_imported"] >= 1
    assert reconciliation["safe_to_cut_over"] is False

    with app.app_context():
        assert Brand.query.filter_by(id=brand.id).one().name == original_brand_name
        assert Campaign.query.filter_by(id=campaign.id).one().goal == original_campaign_goal


def test_posting_window_defers_to_next_allowed_utc_hour():
    from marketing_engines.campaign_runner import _next_posting_window
    now = datetime(2026, 12, 10, 12, 45, tzinfo=timezone.utc)
    assert _next_posting_window(now, [9, 15, 15]) == datetime(
        2026, 12, 10, 15, 0, tzinfo=timezone.utc
    )
    assert _next_posting_window(
        datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc), [9, 15]
    ) == datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    assert _next_posting_window(now, [12, 15]) is None
    assert _next_posting_window(now, []) is None


def test_workflow_media_actions_respect_tenant_generation_switches(marketing_db):
    from marketing_engines.workflow_handlers import _assert_media_generation_enabled
    user = marketing_db
    with app.app_context():
        settings = V2SocialAutomationSettings(tenant_id=user.id)
        settings.media_generation = {"image": False, "video": True}
        db.session.add(settings)
        db.session.commit()
        with pytest.raises(ValueError, match="Image generation is disabled"):
            _assert_media_generation_enabled(user.id, "image")
        _assert_media_generation_enabled(user.id, "video")


def test_social_posting_hours_can_be_cleared_to_disable_window(marketing_db):
    from marketing_engines.social_settings import update_social_settings, get_or_create_social_settings
    user = marketing_db
    with app.app_context():
        settings = get_or_create_social_settings(user.id)
        assert settings.posting_hours == []
        update_social_settings(tenant_id=user.id, data={"posting_hours": [9, 15]})
        assert settings.posting_hours == [9, 15]
        update_social_settings(tenant_id=user.id, data={"posting_hours": []})
        assert settings.posting_hours == []


def test_monthly_social_video_budget_blocks_before_provider_call(marketing_db):
    from marketing_engines.workflow_handlers import _assert_monthly_video_budget_available
    user = marketing_db
    definition = {
        "trigger": {"type": "manual"},
        "steps": [{"key": "video", "type": "generate_video", "config": {"prompt": "A test video"}}],
    }
    with app.app_context():
        settings = V2SocialAutomationSettings.query.filter_by(tenant_id=user.id).first()
        if settings is None:
            settings = V2SocialAutomationSettings(tenant_id=user.id)
            db.session.add(settings)
        settings.monthly_video_budget = 1
        workflow, _ = create_validated_workflow(
            tenant_id=user.id, name="Budget test", definition=definition,
        )
        activate_workflow(tenant_id=user.id, workflow_id=workflow.id)
        run, _ = fire_workflow(
            tenant_id=user.id, workflow_id=workflow.id, trigger_payload={},
            idempotency_key="workflow-video-budget-test",
        )
        step = V2WorkflowStep(
            run_id=run.id, step_key="previous-video", step_type="generate_video",
            position=0, status="succeeded", input_payload={}, output_payload={"asset_type": "video"},
            idempotency_key=f"workflow-step:{run.id}:previous-video",
            started_at=datetime.now(timezone.utc), finished_at=datetime.now(timezone.utc),
        )
        db.session.add(step)
        db.session.commit()
        with pytest.raises(ValueError, match="Monthly social automation video budget reached"):
            _assert_monthly_video_budget_available(user.id)
        settings.monthly_video_budget = 2
        db.session.commit()
        _assert_monthly_video_budget_available(user.id)



def test_legacy_import_is_idempotent_and_never_queues_historical_posts(marketing_db):
    import uuid
    from models import (
        Brand, Campaign as LegacyCampaign, CampaignTask as LegacyCampaignTask,
        SocialCampaign, SocialPost, Workflow, WorkflowTask, WorkflowRun,
    )
    from marketing_engines.legacy_importer import import_legacy_marketing_data
    from marketing_engines.v2_models import (
        V2Brand, V2BrandVersion, V2Campaign, V2CampaignItem,
        V2CampaignTask, V2Workflow, V2WorkflowVersion, V2LegacyImportMap,
    )
    from marketing_engines.v2_execution_models import V2CampaignDelivery

    user = marketing_db
    suffix = uuid.uuid4().hex[:10]
    with app.app_context():
        brand = Brand(user_id=user.id, name=f"Legacy brand {suffix}",
                      primary_color="#123456", custom_instructions="Keep this")
        db.session.add(brand)
        db.session.flush()
        production = LegacyCampaign(
            user_id=user.id, brand_id=brand.id, title=f"Production {suffix}",
            goal="Produce launch assets", status="completed", progress=100,
        )
        social = SocialCampaign(
            user_id=user.id, name=f"Social {suffix}", objective="awareness",
            platforms_json='["facebook"]', status="active",
        )
        db.session.add_all([production, social])
        db.session.flush()
        task = LegacyCampaignTask(
            campaign_id=production.id, name="Storyboard", task_type="storyboard",
            status="completed", progress=100,
        )
        running_task = LegacyCampaignTask(
            campaign_id=production.id, name="In-flight legacy task", task_type="render",
            status="running", progress=45,
        )
        post = SocialPost(
            user_id=user.id, campaign_id=social.id, platform="facebook",
            caption="Already scheduled legacy post", status="scheduled",
            scheduled_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
        workflow = Workflow(
            legacy_id=f"legacy-{suffix}", user_id=user.id, brand_id=brand.id,
            campaign_id=production.id, name=f"Manual workflow {suffix}",
            trigger="manual", status="completed",
        )
        # Legacy rows without a tenant owner must never leak into this tenant's import.
        unowned_workflow = Workflow(
            legacy_id=f"unowned-{suffix}", user_id=None,
            name=f"Unowned legacy workflow {suffix}",
            trigger="legacy", status="completed",
        )
        db.session.add_all([task, running_task, post, workflow, unowned_workflow])
        db.session.flush()
        node = WorkflowTask(
            workflow_id=workflow.id, task_type="generate_content", node_index=0,
            node_config='{"type":"generate_content","prompt":"Write a short launch draft"}',
            internal_id="draft_copy",
        )
        run = WorkflowRun(
            legacy_id=f"legacy-run-{suffix}", workflow_id=workflow.id,
            workflow_name=workflow.name, status="completed", credits_used=1,
        )
        unowned_run = WorkflowRun(
            legacy_id=f"unowned-run-{suffix}", workflow_id=unowned_workflow.id,
            workflow_name=unowned_workflow.name, status="completed", credits_used=3,
        )
        db.session.add_all([node, run, unowned_run])
        db.session.commit()

        first = import_legacy_marketing_data(user.id)
        db.session.commit()
        second = import_legacy_marketing_data(user.id)
        db.session.commit()

        brand_map = V2LegacyImportMap.query.filter_by(
            tenant_id=user.id, source_table="brands", source_id=str(brand.id)
        ).one()
        assert brand_map.import_status == "imported"
        imported_brand = V2Brand.query.filter_by(id=brand_map.target_id).one()
        version = V2BrandVersion.query.filter_by(brand_id=imported_brand.id).one()
        assert version.guidelines["legacy_profile"]["custom_instructions"] == "Keep this"

        production_map = V2LegacyImportMap.query.filter_by(
            tenant_id=user.id, source_table="campaigns", source_id=str(production.id)
        ).one()
        imported_production = V2Campaign.query.filter_by(id=production_map.target_id).one()
        assert imported_production.brief["campaign_type"] == "production"
        assert imported_production.status == "draft"
        imported_tasks = V2CampaignTask.query.filter_by(campaign_id=imported_production.id).all()
        assert len(imported_tasks) == 2
        assert next(row for row in imported_tasks if row.name == "In-flight legacy task").status == "paused"

        social_map = V2LegacyImportMap.query.filter_by(
            tenant_id=user.id, source_table="social_campaigns", source_id=str(social.id)
        ).one()
        social_post_map = V2LegacyImportMap.query.filter_by(
            tenant_id=user.id, source_table="social_posts", source_id=str(post.id)
        ).one()
        imported_social = V2Campaign.query.filter_by(id=social_map.target_id).one()
        imported_item = V2CampaignItem.query.filter_by(id=social_post_map.target_id).one()
        assert imported_social.brief["campaign_type"] == "social"
        assert imported_item.status == "draft"
        assert imported_item.scheduled_at is None
        assert V2CampaignDelivery.query.filter_by(campaign_item_id=imported_item.id).count() == 0

        workflow_map = V2LegacyImportMap.query.filter_by(
            tenant_id=user.id, source_table="workflows", source_id=str(workflow.id)
        ).one()
        imported_workflow = V2Workflow.query.filter_by(id=workflow_map.target_id).one()
        assert imported_workflow.status == "draft"
        assert V2WorkflowVersion.query.filter_by(workflow_id=imported_workflow.id).count() == 1
        assert V2LegacyImportMap.query.filter_by(
            tenant_id=user.id, source_table="workflow_runs", source_id=str(run.id),
            import_status="snapshot_only",
        ).count() == 1
        assert V2LegacyImportMap.query.filter_by(
            tenant_id=user.id, source_table="workflows", source_id=str(unowned_workflow.id)
        ).count() == 0
        assert V2LegacyImportMap.query.filter_by(
            tenant_id=user.id, source_table="workflow_runs", source_id=str(unowned_run.id)
        ).count() == 0
        assert V2JobOutbox.query.filter_by(tenant_id=user.id).count() == 0
        assert first["brands"] >= 1
        assert first["production_campaigns"] >= 1
        assert first["social_posts"] >= 1
        assert first["workflows"] >= 1
        assert second["brands"] == 0
        assert second["social_posts"] == 0
        assert second["workflows"] == 0
        assert second["already_imported"] >= 6

        from marketing_engines.legacy_compat import build_legacy_marketing_inventory
        report = build_legacy_marketing_inventory(user.id)["reconciliation"]
        assert report["tables"]["brands"]["changed_since_import"] == 0
        assert report["tables"]["social_posts"]["not_yet_imported"] == 0
        brand.custom_instructions = "Changed after import; requires reconciliation"
        db.session.commit()
        changed_report = build_legacy_marketing_inventory(user.id)["reconciliation"]
        assert changed_report["tables"]["brands"]["changed_since_import"] == 1
        assert changed_report["safe_to_cut_over"] is False

        # Clean only legacy fixtures created by this test.
        db.session.delete(post)
        db.session.delete(node)
        db.session.delete(run)
        db.session.delete(unowned_run)
        db.session.delete(unowned_workflow)
        db.session.delete(workflow)
        db.session.delete(task)
        db.session.delete(running_task)
        db.session.delete(production)
        db.session.delete(social)
        db.session.delete(brand)
        db.session.commit()
