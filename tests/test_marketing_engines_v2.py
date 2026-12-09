import pytest
from datetime import datetime, timezone, timedelta

from app import app
from models import db, User
from marketing_engines.services import (
    DomainError, create_brand, create_campaign, approve_campaign, schedule_campaign,
)
from marketing_engines.automation import create_validated_workflow, activate_workflow, fire_workflow
from marketing_engines.campaigns import create_campaign_item, approve_campaign_item, approve_campaign_with_event, queue_campaign_execution, retry_campaign_delivery
from marketing_engines.campaign_runner import execute_campaign
from marketing_engines.services import create_brand_asset
from marketing_engines.v2_models import V2Campaign, V2WorkflowRun, V2JobOutbox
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
            V2Brand, V2BrandVersion, V2BrandAsset, V2Campaign, V2CampaignItem,
            V2Workflow, V2WorkflowVersion, V2WorkflowRun, V2JobOutbox,
        )
        from marketing_engines.v2_execution_models import (
            V2CampaignApproval, V2CampaignDelivery, V2CampaignEvent,
            V2WorkflowStep, V2WorkflowStepAttempt,
        )
        tenant_id = user.id
        campaign_ids = db.session.query(V2Campaign.id).filter_by(tenant_id=tenant_id)
        item_ids = db.session.query(V2CampaignItem.id).filter(V2CampaignItem.campaign_id.in_(campaign_ids))
        workflow_ids = db.session.query(V2Workflow.id).filter_by(tenant_id=tenant_id)
        run_ids = db.session.query(V2WorkflowRun.id).filter(V2WorkflowRun.tenant_id == tenant_id)
        step_ids = db.session.query(V2WorkflowStep.id).filter(V2WorkflowStep.run_id.in_(run_ids))
        V2WorkflowStepAttempt.query.filter(V2WorkflowStepAttempt.step_id.in_(step_ids)).delete(synchronize_session=False)
        V2WorkflowStep.query.filter(V2WorkflowStep.run_id.in_(run_ids)).delete(synchronize_session=False)
        V2JobOutbox.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        V2WorkflowRun.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        V2WorkflowVersion.query.filter(V2WorkflowVersion.workflow_id.in_(workflow_ids)).delete(synchronize_session=False)
        V2Workflow.query.filter_by(tenant_id=tenant_id).delete(synchronize_session=False)
        V2CampaignDelivery.query.filter(V2CampaignDelivery.campaign_item_id.in_(item_ids)).delete(synchronize_session=False)
        V2CampaignApproval.query.filter(V2CampaignApproval.campaign_id.in_(campaign_ids)).delete(synchronize_session=False)
        V2CampaignEvent.query.filter(V2CampaignEvent.campaign_id.in_(campaign_ids)).delete(synchronize_session=False)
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
        "steps": [{"key": "draft-copy", "type": "generate_text", "config": {"brief": "hello"}}],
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
