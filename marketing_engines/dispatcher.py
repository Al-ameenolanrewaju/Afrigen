"""Topic dispatcher for the durable marketing outbox.

Provider adapters are supplied by the application at worker startup. Missing
adapters fail visibly and are retried by the outbox policy; nothing publishes
silently or falls back to a legacy implementation.
"""
from marketing_engines.campaign_runner import execute_campaign
from marketing_engines.workflow_runner import execute_workflow_run


class UnsupportedMarketingJob(ValueError):
    pass


def build_dispatcher(*, campaign_publishers=None, workflow_handlers=None):
    campaign_publishers = campaign_publishers or {}
    workflow_handlers = workflow_handlers or {}

    def dispatch(topic, payload, idempotency_key, worker_id="marketing-v2-worker"):
        if not isinstance(payload, dict):
            raise ValueError("Marketing job payload must be an object.")
        if topic == "campaign.execute":
            campaign_id = payload.get("campaign_id")
            if not campaign_id:
                raise ValueError("campaign.execute requires campaign_id.")
            execute_campaign(
                campaign_id=campaign_id,
                publisher_handlers=campaign_publishers,
            )
            return
        if topic in ("workflow.execute", "workflow.resume"):
            run_id = payload.get("run_id")
            if not run_id:
                raise ValueError(f"{topic} requires run_id.")
            execute_workflow_run(run_id=run_id, handlers=workflow_handlers, worker_id=worker_id)
            return
        raise UnsupportedMarketingJob(f"Unsupported marketing job topic: {topic}")

    return dispatch
